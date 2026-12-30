"""Opt-in speech for completed Cardputer replies. No cloud calls by default."""

import asyncio
import os
import re

import aiohttp

RATE = 24000
MAX_CHARS = 650
SLOTS = asyncio.Semaphore(2)
# A fixed program; the model's reply is plain UTF-8 data on stdin, never code.
_SAPI = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$text = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::UTF8).ReadToEnd()
$s = [System.Speech.Synthesis.SpeechSynthesizer]::new()
$language = if ($text -match '[\u0400-\u04ff]') { 'ru' } else { 'en' }
$voice = $s.GetInstalledVoices() | Where-Object {
  $_.Enabled -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq $language
} | Select-Object -First 1
if ($voice) { $s.SelectVoice($voice.VoiceInfo.Name) }
$fmt = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(24000,16,1)
$buffer = [IO.MemoryStream]::new()
$s.SetOutputToAudioStream($buffer,$fmt)
$s.Speak($text)
$s.Dispose()
[Console]::OpenStandardOutput().Write($buffer.ToArray(),0,$buffer.Length)
"""


def engine():
    return os.getenv("M5_TTS", "windows" if os.name == "nt" else "off").lower()


async def windows(text):
    if os.name != "nt":
        raise ValueError("Голос Windows недоступен")
    child = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        _SAPI,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=0x08000000,
    )
    try:
        pcm, _ = await child.communicate(text.encode())
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    if child.returncode:
        raise ValueError("Проверьте голоса Windows")
    return pcm


async def openai(text):
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise ValueError("Нужен OPENAI_API_KEY на ПК")
    async with (
        aiohttp.ClientSession() as client,
        client.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": "gpt-4o-mini-tts",
                "voice": "coral",
                "input": text,
                "response_format": "pcm",
            },
            allow_redirects=False,
        ) as response,
    ):
        if response.status != 200 or response.content_type not in (
            "audio/pcm",
            "audio/raw",
            "application/octet-stream",
        ):
            raise ValueError(f"OpenAI Speech: HTTP {response.status}")
        return await response.read()


async def synthesize(reply):
    text = re.sub(r"\x60{3}.*?(?:\x60{3}|$)", " … ", reply, flags=re.DOTALL)
    text = " ".join(re.sub(r"https?://\S+|[*_#\x60]", "", text).split())
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0] + ". Продолжение на экране."
    backend = {"windows": windows, "openai": openai}.get(engine())
    if not backend:
        raise ValueError("На мосту отключена речь")
    async with asyncio.timeout(24), SLOTS:
        pcm = await backend(text or "Ответ на экране.")
    if not pcm or len(pcm) % 2 or len(pcm) > RATE * 2 * 180:
        raise ValueError("Неверный формат звука")
    return pcm
