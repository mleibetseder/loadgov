"""packaging/install.sh: guards on the live deploy path. They were in test_shadow_compare.py; that file went with
the retired shadow-compare tooling (ILM-47), these three stay because they protect every install."""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "packaging" / "install.sh"


def test_install_script_syntax_and_legacy_copy():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    text = SCRIPT.read_text()
    assert 'install_tree "$src/legacy" "$prefix/legacy"' in text


def test_install_script_installs_the_compat_shims():
    text = SCRIPT.read_text()
    assert 'install_tree "$src/compat" "$prefix/compat"' in text
    assert 'chown -R root:root "$to.new"' in text and 'chmod -R u+rwX,go-w "$to.new"' in text


def test_install_script_always_reinstalls_the_loadgov_package():
    text = SCRIPT.read_text()
    sync = text.split("uv sync", 1)[1].split("\nln ", 1)[0]
    assert "--reinstall-package loadgov" in sync
