"""The Zenodo deposit API, as far as the publishing transport needs it.

Two things are deliberately missing:

* **There is no publish().**  A deposit is a draft until somebody decides it is
  a record: publishing registers a DataCite DOI, and undoing it needs a support
  request once the 30 day window has passed.  Leaving the action out of this
  module is stronger than defaulting it off in a flag, so a caller cannot
  publish by accident.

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

import json
import os
import urllib.error
import urllib.parse
import urllib.request

PRODUCTION = "https://zenodo.org/api"
SANDBOX = "https://sandbox.zenodo.org/api"

USER_AGENT = "xiv-publish/0.0.1 (+https://biohackrxiv.org/)"


class ZenodoError(RuntimeError):
    """An API call failed.  Carries the status and the body Zenodo sent back."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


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

    def _request(self, method, url, *, body=None, content_type=None):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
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
        """Create an empty draft and return it (with its links.bucket)."""
        style = dict(metadata, prereserve_doi=True) if prereserve_doi else dict(metadata)
        return self._json_request("POST", "/deposit/depositions", {"metadata": style})

    def get_deposition(self, deposition_id):
        return self._json_request("GET", f"/deposit/depositions/{deposition_id}")

    def update_metadata(self, deposition_id, metadata):
        return self._json_request(
            "PUT", f"/deposit/depositions/{deposition_id}", {"metadata": metadata}
        )

    def delete_deposition(self, deposition_id):
        """Delete a draft (or a published record inside the 30 day window)."""
        self._request("DELETE", f"{self.base_url}/deposit/depositions/{deposition_id}")
        return True

    # -- files -------------------------------------------------------------

    def upload_file(self, deposition, path, name=None):
        """PUT a file into the deposition's bucket, which is how files go in.

        The bucket link is per deposition and takes the file by name; the
        traditional POST .../files endpoint is not used because the bucket is
        what the API returns in `links` and what the 50 GB limit is documented
        for.
        """
        bucket = deposition.get("links", {}).get("bucket")
        if not bucket:
            raise ZenodoError(f"deposition {deposition.get('id')} has no bucket link")
        name = name or os.path.basename(path)
        with open(path, "rb") as source:
            body = source.read()
        url = f"{bucket}/{urllib.parse.quote(name)}"
        # The bucket takes the file as an opaque body and rejects anything else:
        # sending application/pdf gets HTTP 415 "Invalid 'Content-Type' header.
        # Expected one of: application/octet-stream" (measured 2026-11-23).
        _, uploaded = self._request(
            "PUT", url, body=body, content_type="application/octet-stream"
        )
        return uploaded

    def files(self, deposition_id):
        return self._json_request("GET", f"/deposit/depositions/{deposition_id}/files")

    def delete_file(self, deposition_id, file_id):
        """Remove one file from a draft, to re-upload it under another name."""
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
        return deposition.get("metadata", {}).get("prereserve_doi", {}).get("doi")
