"""The lab console's pure parts: the proxy configuration, the certificate names, the origins
a browser may sign in from, and how a guest's gateway is read."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import lab_console  # noqa: E402
from tools.riglib import RigError  # noqa: E402

TEMPLATE = """upstream server {
        server server:3000;
    }
    map $request_uri $proxy_secret { default "${NGINX_PROXY_SECRET}"; }
"""


class ProxyConfigTest(unittest.TestCase):
    def test_points_the_servers_proxy_at_the_console_on_this_host(self) -> None:
        config = lab_console.render_proxy_config(TEMPLATE, 3300, "s3cret")
        self.assertIn("server host.docker.internal:3300;", config)
        self.assertIn('default "s3cret";', config)
        self.assertNotIn("server:3000", config)

    def test_refuses_a_proxy_configuration_it_no_longer_recognizes(self) -> None:
        with self.assertRaises(RigError):
            lab_console.render_proxy_config("upstream server { server app:8080; }", 3300, "s")


class NamesTest(unittest.TestCase):
    def test_names_every_host_address_in_the_proxy_certificate(self) -> None:
        self.assertEqual(lab_console.certificate_sans(["10.0.0.10", "192.168.121.1"]), "IP:10.0.0.10,IP:192.168.121.1")

    def test_trusts_sign_ins_from_localhost_and_every_host_address(self) -> None:
        self.assertEqual(lab_console.trusted_origins(["10.0.0.10"], 3300), "http://localhost:3300,http://10.0.0.10:3300")

    def test_gives_each_machine_its_own_enrollment_id(self) -> None:
        self.assertEqual(lab_console.enrollment_id("debian12"), "lab-debian12")


class EnrollmentCaEnvTest(unittest.TestCase):
    """The console is handed the dev CA to sign self-enrolled certificates with — the same CA nginx
    trusts — only once that CA has been made."""

    def test_is_empty_before_the_ca_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = lab_console.STATE_DIR
            lab_console.STATE_DIR = Path(tmp)
            try:
                self.assertEqual(lab_console.enrollment_ca_env(), {})
            finally:
                lab_console.STATE_DIR = original

    def test_carries_the_ca_certificate_and_key_once_made(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = lab_console.STATE_DIR
            lab_console.STATE_DIR = Path(tmp)
            try:
                certs = lab_console.certs_dir()
                certs.mkdir(parents=True)
                (certs / "ca.crt").write_text("CERT-PEM", encoding="ascii")
                (certs / "ca.key").write_text("KEY-PEM", encoding="ascii")
                env = lab_console.enrollment_ca_env()
                self.assertEqual(env["ENROLLMENT_CA_CERT_PEM"], "CERT-PEM")
                self.assertEqual(env["ENROLLMENT_CA_KEY_PEM"], "KEY-PEM")
            finally:
                lab_console.STATE_DIR = original


class GatewayTest(unittest.TestCase):
    def test_reads_the_default_gateway_of_ip_route(self) -> None:
        route = "default via 192.168.121.1 dev eth0 proto dhcp metric 100\n"
        self.assertEqual(lab_console.gateway_from_route(route), "192.168.121.1")

    def test_has_no_gateway_without_a_default_route(self) -> None:
        self.assertIsNone(lab_console.gateway_from_route(""))
        self.assertIsNone(lab_console.gateway_from_route("default via"))


if __name__ == "__main__":
    unittest.main()
