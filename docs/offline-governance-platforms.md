# 离线治理证据的平台边界

当前三个离线端点 `gve_us_form4a_offline`、`cninfo_cn_ownership_offline`、`hkex_hk_form3a_offline`
依赖 Python 的 POSIX 目录描述符读取能力：`os.open` 支持 `dir_fd`，并提供
`O_DIRECTORY`、`O_NOFOLLOW` 和 `O_NONBLOCK`。macOS / Linux 也按实际能力检查。

原生 Windows 当前不支持这条读取路径。能力不足时，适配器在打开输入目录、清单或原件之前拒绝读取，
返回 `failed`、空证据及固定诊断 `ValueError: UNSUPPORTED_LOCAL_PLATFORM`。
这表示平台能力不支持，不表示没有样本、样本损坏或披露内容为否。

适配器不会退回普通路径打开或放宽原件绑定要求。Windows 原件读取需要单独实现同等级的安全边界并验证；
本次能力缺失模拟测试不能替代 Windows 实机验收。此限制针对上述离线治理端点，不扩大为工作台其他功能的平台结论。
