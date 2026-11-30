"""The Zenodo deposit API, as far as the publishing transport needs it.

Two rules shape this module:

* **Nothing publishes itself.**  publish_deposition() exists, because publishing
  is the point of the whole exercise, but no other method calls it and the
  command line only publishes when asked in so many words.  A draft can be
  edited or deleted freely; a published record has a registered DataCite DOI, a
  public landing page, and after Zenodo's 30 day window only its metadata can
  change.

* **The token is never taken from an argument or a file**, only from
  $ZENODO_TOKEN.  A command line is visible in ps(1) to every user on the box,
  and a token file is one `git add -A` away from being published.

While a deposit is a draft it can be edited and deleted with the same token,
which is what makes the sandbox unnecessary for trying things out -- but the
sandbox exists (https://sandbox.zenodo.org, test DOIs, separate accounts) and
`base_url` takes it.

The metadata schema is Zenodo's legacy deposit schema (title, upload_type,
creators with a single "name" field, ...).  Zenodo now runs on InvenioRDM, but
/api/deposit/depositions still accepts this schema and answers with the bucket
link used for uploads -- checked against zenodo.org on 2026-11-23.
"""

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

PRODUCTION = "https://zenodo.org/api"
SANDBOX = "https://sandbox.zenodo.org/api"

USER_AGENT = "xiv-publish/0.0.1 (+https://biohackrxiv.org/)"


class ZenodoError(RuntimeError):
    """An API call failed.  Carries the status and the body Zenodo sent back.

    404 and 410 mean "this record is gone" while 500 means "try again later", so the
    status is kept: a caller has to be able to tell those apart before it decides to
    retire a version.
    """

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


def record_status(recid, base_url=PRODUCTION, timeout=45):
    """Ask Zenodo whether a record still exists, without a token.

    Returns the HTTP status: 200 for a record, 404 or 410 for one that is gone --
    410 is what a deleted record answers, which is worth telling apart from "the
    network is down" (None), because only the former is evidence that a version
    should be retired.
    """
    url = f"{base_url.rstrip('/')}/records/{recid}"
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


class Zenodo:
    def __init__(self, token=None, base_url=PRODUCTION, timeout=120):
        self.token = token or os.environ.get("ZENODO_TOKEN")
        if not self.token:
            raise ZenodoError(
                "no token: set $ZENODO_TOKEN to a Zenodo personal access token "
                "with deposit:write (and deposit:actions to edit or delete a draft)")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # -- plumbing ----------------------------------------------------------

    def _request(self, method, url, *, body=None, content_type=None,
                 accept="application/json"):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": accept,
            "User-Agent": USER_AGENT,
        }
        if body is not None:
            headers["Content-Type"] = content_type or "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read().decode() or "null"
                return response.status, json.loads(payload)
        except urllib.error.HTTPError as error:
            payload = error.read().decode(errors="replace")
            raise ZenodoError(
                f"{method} {url} failed with HTTP {error.code}", error.code, payload
            ) from None

    def _json_request(self, method, path_or_url, document=None):
        url = path_or_url if path_or_url.startswith("http") else self.base_url + path_or_url
        body = None if document is None else json.dumps(document).encode()
        return self._request(method, url, body=body)[1]

    # -- deposits ----------------------------------------------------------

    def create_deposition(self, metadata, *, prereserve_doi=True):
        """Create an empty draft and return it (with its links.bucket).

        The draft comes back with a reserved DOI in metadata.prereserve_doi,
        i.e. 10.5281/zenodo.<recid>.  That DOI is a preview: it is not
        registered with DataCite, so doi.org answers 404 for it until the record
        is published.  Keeping the flag means older API deployments still
        reserve; on zenodo.org a DOI is reserved when the draft is created
        whether or not the flag is sent (measured 2026-11-23).
        """
        style = dict(metadata, prereserve_doi=True) if prereserve_doi else dict(metadata)
        return self._json_request("POST", "/deposit/depositions", {"metadata": style})

    def new_version(self, recid):
        """Open a draft for the next version of a published record.

        A published record's files cannot be changed; a version can.  The draft
        comes back with the same conceptrecid, so the concept DOI it will keep
        is already known before anything is uploaded.
        """
        return self._json_request("POST", f"{self.base_url}/records/{recid}/versions")

    def clear_draft_files(self, deposition_id):
        """Remove every file from a draft, so a re-upload starts from nothing.

        Inherited files are the point: a version draft starts with the previous
        version's files, and uploading a slightly different set on top of them
        would leave both.
        """
        removed = []
        for entry in self.draft_files(deposition_id):
            self.delete_draft_file(deposition_id, entry["key"])
            removed.append(entry["key"])
        return removed

    def get_deposition(self, deposition_id):
        return self._json_request("GET", f"/deposit/depositions/{deposition_id}")

    def update_metadata(self, deposition_id, metadata):
        return self._json_request(
            "PUT", f"/deposit/depositions/{deposition_id}", {"metadata": metadata}
        )

    # -- editing a published record ---------------------------------------
    # The legacy deposit API refuses a PUT on a record that is already published (404);
    # the records API edits one by opening a draft of it, putting the metadata back and
    # publishing that draft, which updates the record *in place* -- same recid, same
    # DOI, no new version.  Editing is additive here by construction: the metadata is
    # the record's own, round-tripped, with one field added.

    RECORDS_ACCEPT = "application/vnd.inveniordm.v1+json"

    def record_metadata(self, recid):
        """A published record's metadata, in the shape the records API edits."""
        return self._request(
            "GET", f"{self.base_url}/records/{recid}",
            accept=self.RECORDS_ACCEPT)[1].get("metadata") or {}

    def edit_draft(self, recid):
        return self._request("POST", f"{self.base_url}/records/{recid}/draft",
                             body=b"", content_type="application/json",
                             accept=self.RECORDS_ACCEPT)[1]

    def update_record_draft(self, recid, metadata):
        return self._request("PUT", f"{self.base_url}/records/{recid}/draft",
                             body=json.dumps({"metadata": metadata}).encode(),
                             accept=self.RECORDS_ACCEPT)[1]

    def publish_edit(self, recid):
        return self._request(
            "POST", f"{self.base_url}/records/{recid}/draft/actions/publish",
            body=b"", content_type="application/json",
            accept=self.RECORDS_ACCEPT)[1]

    def publish_deposition(self, deposition_id, attempts=3):
        """Publish a draft: the record becomes public and its DOI is registered.

        The DOI reserved on the draft (10.5281/zenodo.<recid>) starts resolving
        at doi.org and the landing page appears.  What can still change
        afterwards: metadata through this API, and -- according to Zenodo's
        documentation, through the web interface rather than here -- the whole
        record, for 30 days.  After that it takes a support request, so treat
        this call as the decision, not as a step to retry casually.
        """
        last_error = None
        for attempt in range(1, attempts + 1):
            try:
                return self._json_request(
                    "POST", f"/deposit/depositions/{deposition_id}/actions/publish"
                )
            except (OSError, http.client.HTTPException) as error:
                # zenodo.org can drop the connection on this call while the
                # publish it accepted goes ahead in the background: the first
                # attempt of the first published record ended in
                # RemoteDisconnected and the record was still a draft, a retry
                # a minute later answered 202 normally.  So ask what actually
                # happened before trying again -- publishing twice is not a call
                # to make blind.
                last_error = error
                deposition = self.get_deposition(deposition_id)
                if deposition.get("submitted") or deposition.get("state") == "done":
                    return deposition
                if attempt < attempts:
                    time.sleep(2 * attempt)
        raise ZenodoError(
            f"publish of {deposition_id} did not get through after {attempts} "
            f"attempts, and the record is still a draft: {last_error!r}"
        )

    def delete_deposition(self, deposition_id):
        """Delete a draft.  A published record needs the web interface."""

        self._request("DELETE", f"{self.base_url}/deposit/depositions/{deposition_id}")
        return True

    # -- files -------------------------------------------------------------

    def _draft_files_url(self, deposition_id):
        # The InvenioRDM side of the API.  The legacy bucket cannot take a key
        # with a directory in it (PUT <bucket>/contrib/paper.md answers 404,
        # measured 2026-11-23), while this one declares free-form keys, so a
        # record can keep the PDF at the top level and everything else under
        # contrib/.  It also takes the whole key list in one call, which is what
        # fixes the order a reader sees.
        return f"{self.base_url}/records/{deposition_id}/draft/files"

    @staticmethod
    def _key_path(key):
        return urllib.parse.quote(key, safe="")

    def draft_files(self, deposition_id):
        """The files of a draft, as the InvenioRDM API lists them."""
        return self._json_request("GET", self._draft_files_url(deposition_id)).get(
            "entries", []
        )

    def delete_draft_file(self, deposition_id, key):
        """Remove one file from a draft, addressed by its key."""
        self._request(
            "DELETE",
            f"{self._draft_files_url(deposition_id)}/{self._key_path(key)}",
        )
        return True

    def upload_files(self, deposition_id, files, replace=True):
        """Put several files into a draft, in the order given.

        files is a list of (path, key) pairs: the key is the name the file gets
        in the record, so "paper.pdf" lands at the top level and
        "contrib/paper.md" in a directory.  Declaring them in one call keeps the
        order, which matters because the landing page lists the files in it --
        the PDF should be the first thing a reader sees.
        """
        keys = [key for _, key in files]
        if replace:
            for entry in self.draft_files(deposition_id):
                if entry.get("key") in keys:
                    self.delete_draft_file(deposition_id, entry["key"])
        self._json_request(
            "POST", self._draft_files_url(deposition_id), [{"key": key} for key in keys]
        )
        uploaded = []
        for path, key in files:
            base = f"{self._draft_files_url(deposition_id)}/{self._key_path(key)}"
            with open(path, "rb") as source:
                body = source.read()
            # The content endpoint takes the file as an opaque body; anything
            # but application/octet-stream is refused.
            self._request("PUT", base + "/content", body=body,
                          content_type="application/octet-stream")
            uploaded.append(self._json_request("POST", base + "/commit"))
        return uploaded

    def upload_file(self, deposition, path, name=None, replace=True):
        """Put one file into a draft (a thin wrapper around upload_files)."""
        name = name or os.path.basename(path)
        return self.upload_files(deposition["id"], [(path, name)], replace=replace)[0]

    def files(self, deposition_id):
        return self._json_request("GET", f"/deposit/depositions/{deposition_id}/files")

    def delete_file(self, deposition_id, file_id):
        """Remove one file by the id the legacy /files endpoint reports."""
        self._request(
            "DELETE", f"{self.base_url}/deposit/depositions/{deposition_id}/files/{file_id}"
        )
        return True

    # -- what a caller usually wants to show -------------------------------

    @staticmethod
    def draft_url(deposition):
        return deposition.get("links", {}).get("html")

    @staticmethod
    def reserved_doi(deposition):
        """The DOI this record will get on publish, or None."""
        return deposition.get("metadata", {}).get("prereserve_doi", {}).get("doi")

    @staticmethod
    def concept_doi(deposition):
        """The DOI that will cover every version of the record, or None.

        Zenodo gives a record a version DOI (the reserved one) and a concept
        DOI for all versions; the concept recid is the record id minus one, and
        its DOI follows the same 10.5281/zenodo.<recid> rule.
        """
        concept = deposition.get("conceptrecid")
        return f"10.5281/zenodo.{concept}" if concept else None
