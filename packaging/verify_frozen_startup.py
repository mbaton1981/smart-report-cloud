"""Check the packaged TLS runtime and Qt application with an isolated profile."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def run_diagnostic(executable, action, root, environment):
    result_path = root / (action + ".json")
    completed = subprocess.run(
        [str(executable), "--diagnostic", action, "--work", str(root), "--out", str(result_path)],
        cwd=root, env=environment, timeout=40, check=False,
    )
    if completed.returncode != 0 or not result_path.is_file():
        raise RuntimeError(f"Packaged {action} failed (exit code {completed.returncode})")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    if result.get("frozen") is not True:
        raise RuntimeError(f"Packaged {action} did not run in the frozen application")
    return result


def verify_frozen_startup(executable):
    with TemporaryDirectory(prefix="smartreport-frozen-startup-") as directory:
        root = Path(directory)
        local = root / "Local"
        roaming = root / "Roaming"
        for folder in (local, roaming):
            folder.mkdir()
        system = Path(os.environ["SystemRoot"])
        environment = {
            "SystemRoot": str(system),
            "SystemDrive": system.drive,
            "USERPROFILE": str(root),
            "LOCALAPPDATA": str(local),
            "APPDATA": str(roaming),
            "TEMP": str(root),
            "TMP": str(root),
            "PATH": os.pathsep.join((str(system / "System32"), str(system))),
            "QT_QPA_PLATFORM": "offscreen",
            "SMARTREPORT_DATA_DIR": str(local),
            "SMARTREPORT_DB_FILE": str(local / "startup-test.db"),
            "SMARTREPORT_CLOUD_URL": "http://127.0.0.1:1",
        }
        from reportlab.graphics import renderPDF
        from reportlab.graphics.barcode.qr import QrCodeWidget
        from reportlab.graphics.shapes import Drawing
        drawing = Drawing(200, 200)
        drawing.add(QrCodeWidget('{"uqr":1,"tp":1,"cur":"SEK","due":125,"iref":"123456"}',
                                 x=20, y=20, barWidth=160, barHeight=160))
        renderPDF.drawToFile(drawing, str(root / "synthetic-qr.pdf"))
        qr = run_diagnostic(executable, "invoice-qr-local", root, environment)
        if qr.get("currency") != "SEK":
            raise RuntimeError("Packaged invoice QR decoder could not verify a synthetic invoice")
        tls = run_diagnostic(executable, "tls-ram", root, environment)
        if tls.get("certificate_verification") is not True:
            raise RuntimeError("Packaged TLS runtime did not enable certificate and hostname verification")
        result = run_diagnostic(executable, "theme-ram", root, environment)
        if not (result.get("database_opened") is False
                and result.get("server_contacted") is False and result.get("field_unchanged") is True):
            raise RuntimeError("Packaged Qt startup did not produce the expected diagnostic result")
        pdf = run_diagnostic(executable, "pdf-save-ram", root, environment)
        if not (pdf.get("returned_to_owner") and pdf.get("memory_pdf_saved") and pdf.get("same_path_saved")):
            raise RuntimeError("Packaged PDF preview did not open, save and return to its parent window")
        print("Packaged invoice QR, TLS, Qt startup and PDF preview verified with an isolated profile")


if __name__ == "__main__":
    verify_frozen_startup(Path(sys.argv[1]).resolve(strict=True))
