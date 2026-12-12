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

    auto_upload_new_bv = BoolConfig(
        default=True,
        label=_translate("Form", "自动上传新BV录像"),
        description=_translate(
            "Form",
            "首次完成某 BV（新收集）时直接上传，不弹窗询问；"
            "关闭则弹窗询问是否上传",
        ),
    )

    auto_upload_pb = BoolConfig(
        default=True,
        label=_translate("Form", "自动上传破纪录录像"),
        description=_translate(
            "Form",
            "破本 BV 个人最快纪录（PB）时直接上传，不弹窗询问；"
            "关闭则弹窗询问是否上传",
        ),
    )

    open_page_after_upload = BoolConfig(
        default=False,
        label=_translate("Form", "上传成功后打开网站"),
        description=_translate("Form", "上传成功后用系统浏览器打开扫雷网"),
    )
