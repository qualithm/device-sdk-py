import unittest

from device_fakes import FakeCrypto, FakeTransport, Response, wire

from qualithm_device import Credential, CredentialError
from qualithm_device._errors import ReturnError, ShortOfMemoryError
from qualithm_device._provision import DEFAULT_ASK_AGAIN_S, RETURN_PATH, Waiting, ask_to_return

NOW = 1767225600


def held(kind, **more):
    """The `kind` credential the renewal fixture holds."""
    stored = wire("renew")[kind]["current"]
    stored.update(more)
    return Credential.from_dict(stored)


def ask(transport, credential, crypto=None):
    return ask_to_return(transport, crypto, "https://x/", credential, NOW)


class AskToReturnTest(unittest.TestCase):
    def test_a_certificate_signs_for_a_new_one(self):
        issued = {"certificatePem": "new-cert", "caCertificatePem": "new-ca"}
        body = {"data": {"status": "approved", "issued": issued}}
        transport = FakeTransport({RETURN_PATH: Response(200, body)})
        crypto = FakeCrypto()
        answer = ask(transport, held("cert", returnSecret="qm_ret_1"), crypto)
        key, message = crypto.signed[0]
        sent = transport.requests[0][3]
        self.assertEqual(key, "old-key")
        self.assertEqual(
            message,
            ("qualithm-return-v1\n%s\n%s" % (sent["signedAt"], sent["csrPem"])).encode(),
        )
        self.assertEqual(sent["secret"], "qm_ret_1")
        assert isinstance(answer, Credential)
        self.assertEqual(answer.certificate_pem, "new-cert")
        self.assertEqual(answer.private_key_pem, "key-1")
        self.assertIsNone(answer.return_secret)

    def test_waits_a_minute_when_the_answer_names_no_wait(self):
        for given in ({}, {"askAgainSeconds": 0}, {"askAgainSeconds": "60"}):
            data = dict(given, status="waiting")
            answer = ask(FakeTransport({RETURN_PATH: Response(200, {"data": data})}), held("token"))
            assert isinstance(answer, Waiting)
            self.assertEqual(answer.ask_again_s, DEFAULT_ASK_AGAIN_S)
            self.assertIsNone(answer.secret)

    def test_reports_why_it_could_not_ask(self):
        refused = FakeTransport({RETURN_PATH: Response(409, {"message": "credential still works"})})
        with self.assertRaises(ReturnError) as caught:
            ask(refused, held("token"))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(str(caught.exception), "credential still works")
        with self.assertRaises(ReturnError):
            ask(refused, held("cert"))

    def test_too_little_memory_for_tls_is_a_failure_to_retry(self):
        class Short(FakeTransport):
            def request(self, method, url, headers, body):
                raise ShortOfMemoryError("no memory")

        with self.assertRaises(ReturnError) as caught:
            ask(Short(), held("token"))
        self.assertIsNone(caught.exception.status)

    def test_a_credential_keeps_what_it_waits_with_across_a_restart(self):
        credential = held("token", returnSecret="qm_ret_1")
        newer = held("token", token="qm_dsk_new")
        newer.ended = credential
        stored = newer.to_dict()
        again = Credential.from_dict(stored)
        self.assertEqual(again.to_dict(), stored)
        assert again.ended is not None
        self.assertEqual(again.ended.return_secret, "qm_ret_1")
        stored["endedCredential"] = {"kind": "token"}
        with self.assertRaises(CredentialError):
            Credential.from_dict(stored)


if __name__ == "__main__":
    unittest.main()
