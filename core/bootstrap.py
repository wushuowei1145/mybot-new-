"""首次启动时准备本地配置。"""
from pathlib import Path


CONFIG_TEMPLATE = Path(__file__).resolve().parent.parent / "config" / "agents.yaml.example"


def ensure_config(config_path="config/agents.yaml") -> bool:
    """缺少主配置时从模板创建；已有配置始终保留。"""
    path = Path(config_path)
    if path.exists():
        return False
    content = CONFIG_TEMPLATE.read_text(encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as config_file:
            config_file.write(content)
    except FileExistsError:
        # 另一个启动过程可能已创建配置，不覆盖它。
        return False
    return True
