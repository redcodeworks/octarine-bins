"""component_report.py names the failing step and the cause of a failed component build."""

import component_report

LOG = """::warning::stage.sh: bin/x is not a 32-bit Intel 80386 ELF object
[1/2] STEP 3/9: RUN /binaries/scx/build.sh x
compiling
stage.sh: usr/bin/scx has unresolved libraries: libx.so.1
Error: building at STEP "RUN /binaries/scx/build.sh x": exit status 1
"""


def test_the_annotation_names_the_step_and_the_script_message(tmp_path, capsys):
    """The step is the last STEP line; the cause is our script's own message."""
    log = tmp_path / "log"
    log.write_text(LOG)
    assert component_report.main(["error", "scx", str(log)]) == 0
    assert capsys.readouterr().out.strip() == (
        "::error title=component scx failed in RUN /binaries/scx/build.sh x::"
        "stage.sh: usr/bin/scx has unresolved libraries: libx.so.1"
    )


def test_the_summary_has_the_pin_and_the_end_of_the_log(tmp_path, monkeypatch):
    """The summary holds the outcome, the pinned tag and commit and the log tail."""
    log = tmp_path / "log"
    log.write_text(LOG)
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert component_report.main(["summary", "scx", str(log), "failure"]) == 0
    text = summary.read_text()
    assert "Component scx: failure" in text and "pinned: v" in text
    assert "- warning: stage.sh: bin/x is not a 32-bit Intel 80386 ELF object" in text
    assert "failing step: RUN /binaries/scx/build.sh x" in text and LOG.strip() in text
