"""打 wheel 时把示例配置放进包里（docs/macos-app.md §3.2）。项目的元数据都在 pyproject.toml，这里只覆盖 build_py。

根目录的 config/（settings.yaml、assets.yaml、themes/*.yaml）和 .env.example 仍是唯一的一份源文件；build_py 把它们拷成
构建目录里的 tickersentinel/example_config/（.env.example 改名 env.example：点开头的文件打包时容易被漏掉），wheel 安装后
`tsen init` 从这里拷示例（paths.example_config_dir）。editable 安装（开发时）不拷：代码在源码检出里，直接用根目录的 config/。
sdist 里要带上这些源文件：见 MANIFEST.in。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent
EXAMPLE_DIR = "example_config"


def example_files() -> list[tuple[Path, str]]:
    """(源文件, 在 example_config/ 里的相对路径)。"""
    config = ROOT / "config"
    files = [(config / "settings.yaml", "settings.yaml"), (config / "assets.yaml", "assets.yaml")]
    files += [(p, f"themes/{p.name}") for p in sorted((config / "themes").glob("*.yaml"))]
    files.append((ROOT / ".env.example", "env.example"))
    missing = [str(src) for src, _ in files if not src.is_file()]
    if missing or not any(rel.startswith("themes/") for _, rel in files):
        raise FileNotFoundError(f"打包要用的示例配置不全：{', '.join(missing) or 'config/themes/*.yaml'}")
    return files


class BuildPyWithExamples(build_py):
    def run(self) -> None:
        super().run()
        if getattr(self, "editable_mode", False):
            return
        target = Path(self.build_lib) / "tickersentinel" / EXAMPLE_DIR
        if target.exists():
            shutil.rmtree(target)  # 构建目录可能留着上次的旧文件（删掉的主题不能还在包里）
        for src, rel in example_files():
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)

    def get_outputs(self, include_bytecode: bool = True) -> list[str]:
        outputs = super().get_outputs(include_bytecode)
        if getattr(self, "editable_mode", False):
            return outputs
        target = Path(self.build_lib) / "tickersentinel" / EXAMPLE_DIR
        return outputs + [str(target / rel) for _, rel in example_files()]


setup(cmdclass={"build_py": BuildPyWithExamples})
