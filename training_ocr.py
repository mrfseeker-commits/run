"""Read training cells and cross-check printed dates against the intended week."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageOps

# Verified transcriptions of recurring cells from the club's 2026 Aug–Dec tables.
# No nearest-neighbour matching: a changed digit must cause a fresh reading.
TEMPLATES = json.loads(Path(__file__).with_name("training_templates.json").read_text("utf-8"))


def cell_ink(cell: Image.Image) -> Image.Image:
    # Red and sky-blue text have poor contrast in a conventional grayscale image.
    red, green, blue = cell.convert("RGB").split()
    return ImageChops.darker(ImageChops.darker(red, green), blue)


def fingerprint(gray: Image.Image) -> str:
    mask = gray.point(lambda n: 255 if n < 190 else 0, mode="1")
    box = mask.getbbox()
    if not box:
        return ""
    mask = mask.crop(box)
    size = ("%dx%d:" % mask.size).encode("ascii")
    return hashlib.sha256(size + mask.tobytes()).hexdigest()[:24]


def read_text(gray: Image.Image, language: str) -> str:
    png = BytesIO()
    ImageOps.expand(gray, border=10, fill=255).save(png, format="PNG")
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", language, "--psm",
         "6" if gray.height > 45 else "7"],
        input=png.getvalue(), capture_output=True, timeout=12, check=True,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    return " ".join(result.stdout.decode("utf-8").split())


def reconcile(mixed: str, korean: str, english: str, binary: str) -> str:
    """Do not infer distances, repetitions or times from previous weeks."""
    # A shared language model can make the same error on two gray images.
    # An alternate contrast reading must not contradict a race or event name.
    event_names = {
        tuple(re.findall(r"[가-힣]*(?:마라톤|대회)", line))
        for line in (mixed, korean, binary) if re.search(r"마라톤|대회", line)
    }
    if len(event_names) > 1:
        return ""

    # A combined workout can have a second Korean label after the interval.
    # Parse the two agreed parts separately rather than dropping the second one.
    if all(line.count("/") == 1 for line in (mixed, korean, english, binary)):
        halves = [line.split("/") for line in (mixed, korean, english, binary)]
        tail = halves[1][1].strip()
        if (re.fullmatch(r"[가-힣 ]{2,30}", tail)
                and all(halves[i][1].strip() == tail for i in (0, 3))
                and re.search(r"\d+m\s*[x×]", halves[2][0], re.I)):
            main = reconcile(*(parts[0].strip() for parts in halves))
            return f"{main} / {tail}" if main else ""

    dual = re.search(r"\bLSD\s+(\d{1,2})\s*/\s*(\d{1,2})\s*km$", english, re.I)
    if dual:
        suffix = rf"\s+{dual[1]}\s*/\s*{dual[2]}\s*[kK][mM]$"
        prefix = re.match(r"^([가-힣 ]+?)\s+[^가-힣]+", mixed)
        if prefix and korean.startswith(prefix[1] + " ") and re.search(suffix, mixed):
            return f"{prefix[1]} LSD {dual[1]} / {dual[2]} km"

    if (english.startswith("JTBC ") and mixed == korean
            and re.fullmatch(r"\d{4} 마라톤 / 계족산 \d회전", mixed)):
        return "JTBC " + mixed.split(" ", 1)[1]

    # Korean recognition frequently reads the m and set suffixes as digits.
    # Use a complete English measurement and a separately read Korean prefix.
    prefix = re.match(r"^((?:[가-힣, ]+\s*/\s*)?카이스트(?:\s*업힐)?)\s*(\d+)", korean)
    track = re.search(r"\b([1-9]\d{1,4})m\s*[x×]\s*([1-9]\d?(?:\.5)?)\s*set$", english, re.I)
    if prefix and track and prefix[2].startswith(track[1]):
        if re.search(r"\d+m\b", korean) and prefix[2] != track[1]:
            return ""
        dist, count = track.groups()
        # A conflicting fully legible set count is unsafe to auto-publish.
        for line in (mixed, binary):
            other = re.search(r"(\d+)m\s*[x×]\s*(\d+(?:\.\d+)?)\s*set$", line, re.I)
            if other and other.groups() != track.groups():
                return ""
        return f"{prefix[1]} {dist}m x {count}set"

    distance = re.search(r"\b([1-9]\d?(?:\.\d+)?)\s*km$", english, re.I)
    long_run = re.fullmatch(r"((?:[가-힣, ]+\s*/\s*)?갑천\s*장거리)\s*(\d+(?:\.\d+)?).*", mixed)
    if distance and long_run and long_run[2].startswith(distance[1]):
        if re.search(r"[/+]", mixed.split("장거리", 1)[-1]):
            return ""
        if re.search(r"km$", mixed, re.I) and long_run[2] != distance[1]:
            return ""
        return f"{long_run[1]} {distance[0]}"

    sustained = re.search(r"\b(\d{1,2},\d{3}m)\b", english, re.I)
    if sustained and mixed.startswith("카이스트 " + sustained[1][:-1]) and mixed.endswith("지속주"):
        return f"카이스트 {sustained[1]} 지속주"
    if re.fullmatch(r"카이스트 \(\d+(?:\s*\+\s*\d+)+\s*\) x \d{1,2}set", mixed):
        if english.endswith(mixed.split(" ", 1)[1]):
            return mixed

    # A second pass must support the entire line. Reject mixed-script garbage
    # and isolated numeric strings in place of a unit or repetition count.
    for text in (mixed, korean, binary):
        if (mixed, korean, binary).count(text) < 2:
            continue
        if not re.fullmatch(r"[가-힣A-Za-z0-9 /.,+()~:×%-]{2,160}", text):
            continue
        if not re.search(r"[가-힣]{2}", text) or text.count("(") != text.count(")"):
            continue
        if re.search(r"[a-zA-Z]", re.sub(r"\b(?:LSD|JTBC|KAIST)\b", "", text)):
            continue
        if re.search(r"\d(?![\d.,]|\s*(?:분|초|시간|회|세트|바퀴|만미|일|월|코스))", text):
            continue
        return re.sub(r"\s*/\s*", " / ", text)
    return ""


def transcribe(cell: Image.Image) -> str:
    gray = cell_ink(cell)
    key = fingerprint(gray)
    if not key:
        return ""
    if key in TEMPLATES:
        return TEMPLATES[key]
    bounds = gray.point(lambda n: 255 if n < 190 else 0).getbbox()
    if gray.height > 45 and bounds and bounds[3] - bounds[1] < 44:
        gray = gray.crop((0, max(0, bounds[1]-4), gray.width, min(gray.height, bounds[3]+4)))
    try:
        return reconcile(
            read_text(gray, "kor+eng"), read_text(gray, "kor"), read_text(gray, "eng"),
            read_text(gray.point(lambda n: 255 if n > 190 else 0), "kor+eng"),
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(f"::warning::OCR 실행 오류 ({type(error).__name__}). 일정표 이미지를 유지합니다.")
        return ""


# Black/red worksheet glyphs. Some slash + digit pairs are connected.
_GLYPHS = {
    '92bb5759e0fd':'0', 'b29000ec6cfc':'0', '2c985831fcf8':'1', '5f47fab4c9aa':'1',
    'ca6aa7d136dc':'2', 'c602d45e169e':'2', 'e5093986ac84':'3', 'b160c457f04a':'3',
    '00a25a25aead':'4', '9585cfe14fe7':'4', 'ff94576cc064':'5', '5569615183c9':'5',
    '2f590902b01f':'6', '91d4ed385d44':'6', '729aff62f33e':'7', 'd48ff7a1ab8a':'7',
    '390bb650c947':'8', 'bfb778d7cc79':'8', '64b2eb796349':'9', 'eaf9889f3bde':'9',
    '1fe6119661ae':'/', '596a18afe84e':'/', 'be39fa047205':'(', 'b38425271e3f':'(',
    '0c1a2ba0236d':'8/', '4e6aeb80389e':'0/', 'f7737c4a36e4':'/4',
}

def read_date_cell(image, sep, top, bottom):
    gray = cell_ink(image.crop((6, top + 1, sep - 1, bottom)))
    ink = gray.point(lambda n: 255 if n < 190 else 0, mode="1")
    start = None
    result = ''
    for x, on in enumerate([*ink.getprojection()[0], 0]):
        if on and start is None:
            start = x
        elif not on and start is not None:
            part = ink.crop((start, 0, x, ink.height))
            part = part.crop(part.getbbox())
            start = None
            token = hashlib.sha256(('%dx%d:'%part.size).encode()+part.tobytes()).hexdigest()[:12]
            char = _GLYPHS.get(token)
            if char is None:
                return None
            if char == '(':
                return result
            result += char
    return None


def check_week(image, sep, bounds, dates):
    mismatches = []
    for day, top, bottom in zip(dates, bounds, bounds[1:]):
        date_str = read_date_cell(image, sep, top, bottom)
        if date_str and date_str not in (str(day.day), f"{day.month}/{day.day}"):
            mismatches.append((day.isoformat(), date_str))
    if len(mismatches) >= 2:
        raise ValueError(f"원본과 예정 주간 날짜 불일치: {mismatches}")
    return mismatches
