"""
SaoleiWang - 配置定义
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication

from plugin_sdk import BoolConfig, OtherInfoBase, TextConfig

from .client import DEFAULT_SITE_URL

_translate = QCoreApplication.translate

REQUEST_TIMEOUT_SEC = 15


class SaoleiWangConfig(OtherInfoBase):
    """扫雷网上传插件配置"""

    site_url = TextConfig(
        default=DEFAULT_SITE_URL,
        label=_translate("Form", "扫雷网地址"),
        description=_translate(
            "Form",
            "扫雷网站点根地址（固定），授权与录像上传都走该域名",
        ),
        placeholder=DEFAULT_SITE_URL,
    )

    ask_on_record = BoolConfig(
        default=True,
        label=_translate("Form", "破纪录时询问上传"),
        description=_translate(
            "Form",
            "仅标准模式、正式且公平的初/中/高级胜局会触发；未连接账号不弹窗",
        ),
    )

    open_page_after_upload = BoolConfig(
        default=False,
        label=_translate("Form", "上传成功后打开网站"),
        description=_translate("Form", "上传成功后用系统浏览器打开扫雷网"),
    )
