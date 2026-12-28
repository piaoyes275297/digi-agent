"""听：用 Windows 内建语音识别（System.Speech）做一次「说完自动停」的听写。

不需要任何云端 key。识别结果以 UTF-8 写文件回传，避免控制台编码问题。
"""
from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

from .logs import data_dir

log = logging.getLogger("stt")

_STT_PS1 = r"""
param([string]$Out, [string]$Culture = "", [int]$TimeoutSec = 9)
try {
  Add-Type -AssemblyName System.Speech
  $recs = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
  if (-not $recs -or $recs.Count -eq 0) {
    [IO.File]::WriteAllText($Out, "NO_RECOGNIZER", [Text.Encoding]::UTF8); exit 9
  }
  $pick = $null
  if ($Culture) { $pick = $recs | Where-Object { $_.Culture.Name -eq $Culture } | Select-Object -First 1 }
  if (-not $pick) { $pick = $recs | Where-Object { $_.Culture.Name -like 'zh*' } | Select-Object -First 1 }
  if (-not $pick) { $pick = $recs[0] }
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($pick.Culture)
  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.SetInputToDefaultAudioDevice()
  $res = $engine.Recognize([TimeSpan]::FromSeconds($TimeoutSec))
  $engine.Dispose()
  if ($null -eq $res) { [IO.File]::WriteAllText($Out, "", [Text.Encoding]::UTF8); exit 3 }
  [IO.File]::WriteAllText($Out, $res.Text, [Text.Encoding]::UTF8)
  exit 0
} catch {
  [IO.File]::WriteAllText($Out, "ERR:" + $_.Exception.Message, [Text.Encoding]::UTF8)
  exit 9
}
"""


class Listener:
    def __init__(self, config):
        self.cfg = config
        self._script = data_dir() / "stt.ps1"
        if not self._script.exists():
            self._script.write_text(_STT_PS1, encoding="utf-8")

    def listen(self, timeout: int | None = None) -> str:
        """阻塞直到说完或超时；返回文本（可能为空串）。异常时抛 RuntimeError。"""
        timeout = int(timeout or self.cfg.get("stt.timeout", 9))
        culture = self.cfg.get("stt.culture", "zh-CN") or ""
        out = Path(tempfile.gettempdir()) / "fangfang_stt.txt"
        try:
            out.unlink()
        except Exception:
            pass
        args = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(self._script), "-Out", str(out), "-TimeoutSec", str(timeout),
        ]
        if culture:
            args += ["-Culture", culture]
        proc = subprocess.run(
            args, capture_output=True, timeout=timeout + 25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = ""
        if out.exists():
            try:
                text = out.read_text(encoding="utf-8").strip()
            except Exception:
                text = ""
        if text.startswith("ERR:"):
            raise RuntimeError(text[4:])
        if text == "NO_RECOGNIZER":
            raise RuntimeError("这台电脑没有安装语音识别引擎")
        log.info("识别结果(%s): %r", proc.returncode, text)
        return text

    def available(self) -> bool:
        try:
            script = (
                "Add-Type -AssemblyName System.Speech;"
                "$r=[System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers();"
                "if($r){'1'}else{'0'}"
            )
            p = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return b"1" in p.stdout
        except Exception:
            return False
