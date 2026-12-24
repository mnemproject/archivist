"""public-tls.sh says which key exchange the host gives, and never fails the setup over it (PQ9a)."""
import os
import pathlib
import re
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/metarium-chain-deployment/assets/public-tls.sh"


def _report(tmp_path, *, has_group: bool, accepts: bool) -> str:
    """Run the script's own function, under its own shell options, against a stand-in `openssl`."""
    body = re.search(r"^key_exchange_report\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.M | re.S).group(0)
    # like the real one: more output after the line looked for, and SIGPIPE ignored
    answer = ("trap '' PIPE; echo CONNECTION ESTABLISHED >&2; for i in $(seq 200); do echo line $i; done 2>/dev/null; exit 0"
              if accepts else "exit 1")
    fake = tmp_path / "openssl"
    fake.write_text("#!/bin/bash\ncase \"$1\" in\n"
                    "  version) echo 'OpenSSL 9.9.9 1 Jan 2030';;\n"
                    f"  list) echo '{'X25519MLKEM768:X25519' if has_group else 'X25519'}';;\n"
                    f"  s_client) {answer};;\nesac\n")
    fake.chmod(0o755)
    limit = tmp_path / "timeout"                     # not on macOS: run the command, drop the limit
    limit.write_text('#!/bin/bash\n[ "$1" = 10 ] || exit 125\nshift\nexec "$@"\n')
    limit.chmod(0o755)
    run = subprocess.run(["bash", "-c", f"set -euo pipefail\n{body}\nkey_exchange_report host.example || true\n"
                          "echo carried-on"], capture_output=True, text=True, timeout=20,
                         env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert run.returncode == 0 and run.stdout.endswith("carried-on\n"), run.stderr
    return run.stdout


def test_hybrid_is_said_when_the_host_accepts_it(tmp_path):
    assert "X25519MLKEM768 (post-quantum hybrid)" in _report(tmp_path, has_group=True, accepts=True)


def test_an_old_openssl_is_called_classical_and_the_setup_carries_on(tmp_path):
    said = _report(tmp_path, has_group=False, accepts=False)
    assert "classical only. OpenSSL 9.9.9 has no X25519MLKEM768" in said and "newer OS image" in said


def test_a_host_that_can_but_does_not_is_told_where_to_look(tmp_path):
    assert "did not accept it" in _report(tmp_path, has_group=True, accepts=False)


def test_the_vhost_names_no_group():
    """An `ssl_ecdh_curve` naming a group the OpenSSL lacks stops nginx from loading."""
    vhost = SCRIPT.read_text().split("<<NGINX")[1].split("\nNGINX\n")[0]
    assert "ssl_ecdh_curve" not in vhost
