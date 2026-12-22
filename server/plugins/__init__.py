"""服务端插件包：每个插件是一个 PensieveModule，零核心改动接入主应用。

新插件 = 本包内一个模块文件（router + 可选 services/生命周期），
并在 DEFAULT_PLUGINS 里加一项。"""

from .agent_api import module as agent_api_plugin
from .diary import module as diary_plugin
from .export import module as export_plugin
from .imports import module as imports_plugin
from .inbox import module as inbox_plugin
from .meta import module as meta_plugin
from .mobile_sync import module as mobile_sync_plugin
from .review import module as review_plugin
from .routing_dataset import module as routing_dataset_plugin
from .thinking import module as thinking_plugin
from .writing import module as writing_plugin

from .judgments import module as judgments_plugin

DEFAULT_PLUGINS = (
    judgments_plugin,
    meta_plugin,
    mobile_sync_plugin,
    writing_plugin,
    diary_plugin,
    review_plugin,
    export_plugin,
    imports_plugin,
    inbox_plugin,
    thinking_plugin,
    routing_dataset_plugin,
    agent_api_plugin,
)
