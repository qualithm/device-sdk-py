import sys
import unittest

import network
from device_fakes import FakeCrypto, FakeTransport, Response, wire

from qualithm_device import Credential, CredentialError, RenewError, renew, renew_proof

JAN_21_2026 = 1768953600
OLD_API = "https://api.test-sg-sin-a.qualithm.com"
NEW_API = "https://api.sg-sin-a.qualithm.com"


class Board:
    """A `machine` module whose chip's ID is `chip_id`, or can't be read when that is None."""

    def __init__(self, chip_id):
        self.chip_id = chip_id

    def unique_id(self):
        if self.chip_id is None:
            raise OSError("no ID")
        return self.chip_id


class NoChipId(FakeTransport):
    """A platform from before `chipId`, which refuses a body field it doesn't know."""

    def __init__(self, case):
        super().__init__()
        self.case = case

    def request(self, method, url, headers, body):
        known = body is None or b"chipId" not in body
        self.responses["/v1/provision/credentials/renew"] = (
            Response(self.case["status"], self.case["body"])
            if known
            else Response(400, {"message": "body.chipId: unknown field"})
        )
        return super().request(method, url, headers, body)


class RenewTest(unittest.TestCase):
    def renewed(self, kind, named):
        """Renew the `kind` fixture, stored with OLD_API, when the response names `named`."""
        case = wire("renew")[kind]
        case["body"]["data"].pop("apiUrl", None)
        if named is not None:
            case["body"]["data"]["apiUrl"] = named
        transport = FakeTransport(
            {"/v1/provision/credentials/renew": Response(case["status"], case["body"])}
        )
        current = Credential.from_dict(dict(case["current"], apiUrl=OLD_API))
        return renew(transport, FakeCrypto(), OLD_API, current, JAN_21_2026)

    def test_takes_the_zone_api_url_the_renewal_names(self):
        for kind in ("token", "cert"):
            self.assertEqual(self.renewed(kind, NEW_API + "/").api_url, NEW_API)

    def test_keeps_the_zone_api_url_when_the_renewal_names_none(self):
        for kind in ("token", "cert"):
            self.assertEqual(self.renewed(kind, None).api_url, OLD_API)
            self.assertEqual(self.renewed(kind, "http://localhost:3000").api_url, OLD_API)

    def test_renews_a_token_with_its_own_basic_auth(self):
        fixture = wire("renew")["token"]
        transport = FakeTransport(
            {"/v1/provision/credentials/renew": Response(fixture["status"], fixture["body"])}
        )
        renewed = renew(
            transport,
            FakeCrypto(),
            "https://x",
            Credential.from_dict(fixture["current"]),
            JAN_21_2026,
        )
        self.assertEqual(renewed.token, "qm_dsk_new")
        self.assertEqual(renewed.expires_at, "2026-03-02T00:00:00.000Z")
        self.assertEqual(renewed.issued_at, "2026-01-21T00:00:00.000Z")
        _, url, headers, sent = transport.requests[0]
        self.assertEqual(url, "https://x/v1/provision/credentials/renew")
        self.assertEqual(headers["authorization"], fixture["authorization"])
        self.assertIsNone(sent)

    def test_renews_a_certificate_with_a_signed_csr_for_a_new_key(self):
        fixture = wire("renew")
        cert = fixture["cert"]
        transport = FakeTransport(
            {"/v1/provision/credentials/renew": Response(cert["status"], cert["body"])}
        )
        crypto = FakeCrypto()
        renewed = renew(
            transport, crypto, "https://x", Credential.from_dict(cert["current"]), JAN_21_2026
        )
        self.assertEqual(renewed.private_key_pem, "key-1")
        self.assertEqual(renewed.certificate_pem, "new-cert")
        self.assertEqual(renewed.expires_at, "2026-03-02T00:00:00.000Z")
        _, _, headers, sent = transport.requests[0]
        self.assertFalse("authorization" in headers)
        signed_at = "2026-01-21T00:00:00.000Z"
        self.assertEqual(
            sent,
            {
                "certificatePem": "old-cert",
                "csrPem": "csr-for-d-1",
                "signedAt": signed_at,
                "signature": "AQJzaWduYXR1cmU=",
            },
        )
        key, message = crypto.signed[0]
        self.assertEqual(key, "old-key")
        self.assertEqual(message, renew_proof(signed_at, "csr-for-d-1"))
        self.assertEqual(
            message, (fixture["proofTag"] + "\n" + signed_at + "\ncsr-for-d-1").encode()
        )

    def renew_on(self, kind, machine, transport):
        """Renew the `kind` fixture where `import machine` gives `machine`."""
        case = wire("renew")[kind]
        before = sys.modules.get("machine")
        sys.modules["machine"] = machine
        try:
            return renew(
                transport,
                FakeCrypto(),
                "https://x",
                Credential.from_dict(case["current"]),
                JAN_21_2026,
            )
        finally:
            if before is None:
                del sys.modules["machine"]
            else:
                sys.modules["machine"] = before

    def sent_on(self, kind, machine):
        """The body the `kind` fixture renews with, where `import machine` gives `machine`."""
        case = wire("renew")[kind]
        transport = FakeTransport(
            {"/v1/provision/credentials/renew": Response(case["status"], case["body"])}
        )
        self.renew_on(kind, machine, transport)
        return transport.requests[0][3]

    def test_renews_without_the_chip_id_when_the_platform_refuses_it(self):
        for kind in ("token", "cert"):
            transport = NoChipId(wire("renew")[kind])
            renewed = self.renew_on(kind, Board(b"\xe6\x61"), transport)
            self.assertEqual(renewed.expires_at, "2026-03-02T00:00:00.000Z")
            first, second = [request[3] for request in transport.requests]
            self.assertEqual(first.pop("chipId"), "e661")
            # The rest is as it was: a certificate's signed request still matches its signature.
            self.assertEqual(second or {}, first)

    def test_asks_once_more_at_most_and_only_after_a_400(self):
        for status, asked in ((400, 2), (401, 1), (409, 1), (429, 1), (503, 1)):
            transport = FakeTransport(
                {"/v1/provision/credentials/renew": Response(status, {"message": "no"})}
            )
            with self.assertRaises(RenewError) as caught:
                self.renew_on("token", Board(b"\xe6\x61"), transport)
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(len(transport.requests), asked)

    def test_sends_the_chip_id_in_hex_on_a_board(self):
        board = Board(b"\xe6a\x4c\x00")
        self.assertEqual(self.sent_on("token", board), {"chipId": "e6614c00"})
        sent = self.sent_on("cert", board)
        self.assertEqual(sent["chipId"], "e6614c00")
        self.assertEqual(sent["csrPem"], "csr-for-d-1")

    def test_sends_the_wifi_address_where_the_chip_cuts_its_id_short(self):
        # Two ESP32-C6s, whose `unique_id` is the same.
        board = Board(b"\x40\x4c\xca\xff\xfe\x51")
        before = network.WLAN.mac
        sent = []
        try:
            for mac in (b"\x40\x4c\xca\x51\x0a\x01", b"\x40\x4c\xca\x51\x0a\x02"):
                network.WLAN.mac = mac
                sent.append(self.sent_on("token", board)["chipId"])
        finally:
            network.WLAN.mac = before
        self.assertEqual(sent, ["404cca510a01", "404cca510a02"])

    def test_renews_without_one_where_the_chip_gives_none(self):
        for board in (Board(b""), Board(None), object()):
            self.assertIsNone(self.sent_on("token", board))
            self.assertFalse("chipId" in self.sent_on("cert", board))

    def test_reports_the_platform_message(self):
        fixture = wire("renew")
        for case in fixture["errors"]:
            transport = FakeTransport(
                {"/v1/provision/credentials/renew": Response(case["status"], case["body"])}
            )
            with self.assertRaises(RenewError) as caught:
                renew(
                    transport,
                    FakeCrypto(),
                    "https://x",
                    Credential.from_dict(fixture["token"]["current"]),
                    0,
                )
            self.assertEqual(str(caught.exception), case["message"])
            self.assertEqual(caught.exception.status, case["status"])

    def test_rejects_a_response_missing_the_new_credential_with_its_status(self):
        for kind, field in (("token", "secret"), ("cert", "certificatePem")):
            case = wire("renew")[kind]
            del case["body"]["data"][field]
            transport = FakeTransport(
                {"/v1/provision/credentials/renew": Response(case["status"], case["body"])}
            )
            current = Credential.from_dict(case["current"])
            with self.assertRaises(RenewError) as caught:
                renew(transport, FakeCrypto(), "https://x", current, JAN_21_2026)
            self.assertEqual(str(caught.exception), "provisioning response has no " + field)
            # The endpoint answered, so the status isn't the None of an unreachable one.
            self.assertEqual(caught.exception.status, case["status"])

    def test_refuses_a_kind_with_no_renewal(self):
        credential = Credential.from_dict(wire("renew")["token"]["current"])
        credential.kind = "psk"
        with self.assertRaises(CredentialError):
            renew(FakeTransport(), FakeCrypto(), "https://x", credential, 0)
