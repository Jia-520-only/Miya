"""从命令行调用与弥娅相同的本地 ComfyUI 工具。"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcpserver.art_service.service import ArtService
from mcpserver.art_service.comfyui import WORKFLOWS


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "search_workflows", "describe_workflow", "generate_workflow", "list_workflows",
            "assist_prompt", "upload_media", "generate", "get_task",
        ),
    )
    parser.add_argument("--workflow", default="image", choices=tuple(WORKFLOWS))
    parser.add_argument("--workflow-path", default="")
    parser.add_argument("--query", default="")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--prompt", default="")
    parameters = parser.add_mutually_exclusive_group()
    parameters.add_argument("--parameters-json", default="{}")
    parameters.add_argument("--parameters-file", type=Path, help="从 UTF-8 JSON 文件读取参数")
    parser.add_argument("--file-path", default="")
    parser.add_argument("--prompt-id", default="")
    parser.add_argument("--wait-seconds", type=int, default=20)
    call = vars(parser.parse_args())
    if parameters_file := call.pop("parameters_file"):
        call["parameters_json"] = parameters_file.read_text(encoding="utf-8-sig")
    call["tool_name"] = "comfyui"
    print(asyncio.run(ArtService().handle_handoff(call)))
