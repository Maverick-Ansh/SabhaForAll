"""Launch one staged benchmark server on Colab using the production CUDA environment."""

import argparse
import os
from pathlib import Path

from sabha import box, catalog

ROOT = "/tmp/skydive"


def launch(name, ctx, port):
    binary = os.path.join(box.prebuilt_dirs(ROOT)[0], "llama-server")
    env = box.llama_env(binary, ROOT)
    if box.llama_cuda_devices(binary, env) != 1:
        raise RuntimeError("Expected one CUDA device on the L4 runtime")
    directory = Path(ROOT, "models", name)
    if name == "judge":
        model = directory / "Qwen3-0.6B-Q8_0.gguf"
        cmd = [
            binary,
            "-m",
            str(model),
            "--alias",
            "judge",
            "-ngl",
            "999",
            "-np",
            "1",
            "-c",
            str(ctx),
            "--jinja",
            "-fa",
            "on",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
    else:
        spec = catalog.SKYDIVE_MODELS[name]
        files = [str(directory / spec[k]) for k in ("file", "mmproj")]
        cmd = box.skydive_llama_cmd(binary, *files, 1, port=port, ctx=ctx)
    print(cmd, flush=True)
    Path(ROOT, "logs", name + ".pid").write_text(str(os.getpid()))
    os.execve(binary, cmd, env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name", choices=[*catalog.SKYDIVE_MODELS, "judge"])
    parser.add_argument("port", type=int)
    parser.add_argument("ctx", type=int)
    args = parser.parse_args()
    launch(args.name, args.ctx, args.port)
