"""xiv-publish: the publishing transport for BioHackrXiv.

Two modules so far:

  paper    read a paper.md directory and turn its YAML header into deposit
           metadata, the same header bhxiv-gen-pdf renders from
  zenodo   the Zenodo deposit API: create a draft, put files in it, and
           deliberately not publish
"""

__version__ = "0.0.1"
