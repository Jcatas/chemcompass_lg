import os
import json
from agents import function_tool


@function_tool
def json_processor(json_path: str) -> dict:
    """
    Read a JSON file and provide a summary.
    """
    if not os.path.exists(json_path):
        return {
            "ok": False,
            "error": f"JSON file does not exist: {json_path}"
        }

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if isinstance(data, list):
            record_count = len(data)
            preview = data[:3]
        elif isinstance(data, dict):
            record_count = len(data)
            preview = dict(list(data.items())[:3])
        else:
            record_count = 1
            preview = str(data)[:500]

        return {
            "ok": True,
            "json_path": json_path,
            "record_count": record_count,
            "preview": preview
        }

    except Exception as e:
        return {
            "ok": False,
            "json_path": json_path,
            "error": str(e)
        }


@function_tool
def txt_processor(txt_path: str) -> dict:
    """
    Read a TXT file and provide a summary.
    """
    if not os.path.exists(txt_path):
        return {
            "ok": False,
            "error": f"TXT file does not exist: {txt_path}"
        }

    try:
        with open(txt_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        line_count = len(lines)
        preview = [line.strip() for line in lines[:10]]

        return {
            "ok": True,
            "txt_path": txt_path,
            "line_count": line_count,
            "preview": preview
        }

    except Exception as e:
        return {
            "ok": False,
            "txt_path": txt_path,
            "error": str(e)
        }