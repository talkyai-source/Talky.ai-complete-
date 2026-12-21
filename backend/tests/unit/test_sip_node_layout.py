"""The HA SIP base config must round-trip through the live reconciler."""
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest

from scripts.reconcile_pjsip_configs import render_shared_endpoint_base_pjsip

ROOT = Path(__file__).resolve().parents[3]
HA = ROOT / "infra/ha"
SIP = HA / "phone/sip"


@pytest.mark.parametrize("node", ["sip1", "sip2"])
def test_base_config_round_trip(node):
    render = runpy.run_path(str(HA / "render.py"))
    data = render["node_values"](render["load_inventory"](HA / "inventory.example"), node)

    def output(name):
        text = (SIP / (name + ".tmpl")).read_text(encoding="utf-8")
        return render["render_text"](text, data, template_name=name)

    text = output("pjsip.conf")
    assert render_shared_endpoint_base_pjsip(text.encode()) == text.encode()
    assert text.count("context=") == 1
    assert "type=registration" not in text
    assert text.count("outbound_proxy=sip:" + data["EDGE_PRIVATE_VIP"]) == 2
    assert "bindaddr=" + data["ACTIVE_ASTERISK_IP"] in output("http.conf")
    assert "bindaddr=0.0.0.0" not in output("http.conf")
    assert "TALKY_TRUNK_STATUS_WRITE_IF_LOCAL_IP=" + data["ACTIVE_ASTERISK_IP"] in output("sip.env")
    assert "ari-users.conf" in output("ari.conf")
    assert "rtpstart=10000" in output("rtp.conf")


def test_shell_syntax_and_role_guards():
    shell = Path("C:/Program Files/Git/bin/bash.exe")
    bash = str(shell) if shell.exists() else shutil.which("bash")
    if not bash:
        pytest.skip("requires Bash")
    for path in [*SIP.glob("*.sh"), SIP / "bin/talky-holds-ip"]:
        subprocess.run([bash, "-n", path.as_posix()], check=True, timeout=10)
    text = (SIP / "setup-asterisk-ha.sh").read_text()
    assert "TALKY_SERVER_ROLES == sip" in text
    assert "restart talky-api" not in text
    gate = SIP / "systemd/talky-inbound-synthetic.service.d/active.conf"
    assert "ExecCondition=/opt/talky-infra/bin/talky-holds-ip" in gate.read_text()
