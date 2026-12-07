

import unittest


class TokenShapeTest(unittest.TestCase):
    """A token is handed to a command line, so the parser must never read one as an option.

    Found on production: a review token minted by token_urlsafe began with "-", and
    `review-show -N1Mjr...` answered "the following arguments are required: token" -- the
    board's editor link answered 404 for that paper, and nothing in the tests had noticed.
    """

    def test_a_token_never_looks_like_an_option(self):
        from xiv_publish.store import new_token
        for _ in range(500):
            token = new_token()
            self.assertTrue(token[0].isalpha(), f"{token!r} could be read as an option")
            self.assertTrue(token.isascii(), token)
            self.assertNotIn("/", token, token)
            self.assertNotIn(" ", token, token)
