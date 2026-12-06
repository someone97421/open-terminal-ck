"""在只挂载源及暂存目录的短命沙箱内复制工作区。"""

import hashlib
import json
import os
import shutil
import stat
import sys
from collections import deque
from pathlib import Path


def _raise_walk_error(error):
    raise error


def inspect_snapshot(source: Path):
    fingerprint = hashlib.sha256()
    links = {}

    def include(entry):
        details = entry.lstat()
        relative = entry.relative_to(source).parts
        mode = details.st_mode
        content = None
        if stat.S_ISLNK(mode):
            content = links[relative] = os.readlink(entry)
        elif stat.S_ISREG(mode):
            with entry.open("rb") as file:
                content = hashlib.file_digest(file, "sha256").hexdigest()
        elif not stat.S_ISDIR(mode):
            raise ValueError("工作区含有无法复制的特殊文件")
        fingerprint.update(json.dumps([
            relative, mode, details.st_dev, details.st_ino, details.st_ctime_ns, details.st_mtime_ns, content,
        ]).encode("ascii") + b"\n")

    include(source)
    for directory, folders, files in os.walk(source, onerror=_raise_walk_error):
        folders.sort()
        for name in sorted(folders + files):
            include(Path(directory) / name)
    # 按链接展开后的位置检查 ..，不能只做字符串路径归一化。
    for link in links:
        parent = list(link[:-1])
        pending = deque(link[-1:])
        followed = 0
        while pending:
            part = pending.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not parent:
                    raise ValueError("符号链接指向工作区之外")
                parent.pop()
                continue
            target = links.get((*parent, part))
            if target is None:
                parent.append(part)
                continue
            followed += 1
            if target.startswith("/") or followed > 40:
                raise ValueError("工作区含有不可移植的符号链接")
            pending.extendleft(reversed(target.split("/")))
    return fingerprint.hexdigest()


def copy_snapshot(source: Path, destination: Path):
    fingerprint = inspect_snapshot(source)
    shutil.copytree(source, destination, symlinks=True)
    return fingerprint


if __name__ == "__main__":
    source = Path(sys.argv[1])
    print(copy_snapshot(source, Path(sys.argv[2])) if len(sys.argv) == 3 else inspect_snapshot(source))
