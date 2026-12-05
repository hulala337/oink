<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-zh-CN-dark.png">
    <img alt="Oink — Oink Is Not only a KVM。你的电脑，合而为一" src=".github/assets/banner-zh-CN-light.png" width="860">
  </picture>
</p>

# Oink — Oink Is Not only a KVM

[English](README.md) | **简体中文** | [日本語](README.ja.md) | [한국어](README.ko.md)

Oink 是 Oink Is Not only a KVM 的缩写，是一款在多台 Windows 和 Mac 设备间建立对等共享网络的现代软件。同时使用任何设备的键盘、鼠标、触摸板操控任意邻近设备，保持统一、原生的操作手感；将多台设备的音频通过连接至一台设备的扬声器或耳机播放；支持剪贴板共享和跨设备拖拽；支持局域网设备自动发现；默认加密传输。

> **修改版声明（GPL-3.0 第 7 条）：** 本仓库（[hulala337/oink](https://github.com/hulala337/oink)）是基于原项目 **[Oink](https://github.com/oinkvm/oink)** 修改的非官方分支，新增对 **Windows Server 2019（build 17763，桌面体验）** 的运行时与 MSI 安装包兼容支持，并通过 GitHub Actions 自动同步上游版本及维护本分支专属在线更新源。本分支并非官方原版发布。

## 安装

**方式一：Windows Server 2019 一键初始化安装（推荐）**
从[本仓库 GitHub Releases](https://github.com/hulala337/oink/releases) 下载 `Install-Oink-Server2019.ps1` 并运行（会自动提权为管理员、导入本分支代码签名证书消除未知发布者拦截、安装全机版 WebView2 运行时、开启 `Audiosrv` 音频服务、校验 SHA-256 并自动下载安装最新 `.msi`；若通过远程桌面管理服务器，可使用同目录附带的 `Keep-ConsoleSession-OnRdpDisconnect.ps1` 在断开 RDP 时保持控制台桌面激活）：
```powershell
powershell -ExecutionPolicy Bypass -File .\Install-Oink-Server2019.ps1
```

**方式二：手动安装**
从[本仓库 GitHub Releases](https://github.com/hulala337/oink/releases) 下载兼容 Windows Server 2019 的 `.msi` 安装包（官方上游发布见 [oinkvm/oink](https://github.com/oinkvm/oink/releases)）。

支持的操作系统和版本：

- **Mac**：Apple 芯片（arm64），macOS 14.2 及以上；Intel（x64），macOS 14.2 及以上（未经测试）
- **Windows**：x64，Windows 10 1809（build 17763）及以上，或 Windows 11。Windows 10 LTSC（如 LTSC 2019 / LTSC 2021）不自带 WebView2 Runtime，请先安装 Microsoft Edge WebView2 Runtime（Evergreen）：https://developer.microsoft.com/microsoft-edge/webview2/
- **Windows Server**：x64，Windows Server 2019（build 17763）及以上，需以**桌面体验（Desktop Experience）**方式安装（Server Core 无图形外壳，不支持）。安装前请先**以管理员身份**为所有用户安装 Microsoft Edge WebView2 Evergreen Runtime，如需使用音频共享请启用并启动 **Windows Audio（`Audiosrv`）** 服务。

如果 SmartScreen 提示“Windows 已保护你的电脑”，仅在出现相应选项时点击 **更多信息 → 仍要运行**。UAC 可能显示发布者未知。

### 赞助

如果这个项目帮助到了你，可以考虑赞助我一些 AI 订阅费用。这些 Token 会让 Oink 发展得更好。

<a href="https://ko-fi.com/hachiwii"><img alt="Ko-fi" src="https://ko-fi.com/img/githubbutton_sm.svg" height="36"></a>

## 贡献

本项目不接受没有上下文的 PR，因为没有人能对代码进行 Review。欢迎通过 [Issues](https://github.com/oinkvm/oink/issues) 提交一切问题反馈和功能请求，在反馈问题时，最好能带上你的设备环境、诊断数据、复现流程和 AI 排查结论。在真实环境中使用和反馈是对该项目的最大贡献。

## 常见问题

**Oink 是基于 Deskflow 或兼容 Deskflow 的吗？**\
不是。Oink 是完全从零开始的项目，使用自研的对等（非客户端-服务端）协议，不兼容其他软件 KVM。

**必须指定一台设备为控制端吗？**\
不必须。Oink 采用对等网络设计，连接在任何设备上的键鼠都可以用来控制其他设备。

**支持共享触摸板手势吗？**\
支持，但 Windows 触摸板未经过测试。

**支持跨操作系统的剪贴板共享和跨设备拖拽吗？**\
支持。剪贴板会在设备间自动同步，也可以直接将文字、图片、文件从一台设备拖拽到另一台设备，甚至直接拖进 Chrome 等应用内。

**个人或商业使用 Oink 需要购买许可吗？**\
不需要。Oink 是以 GPL-3.0-only（附带附加条款）发布的自由软件，可以用于任何个人或商业用途，无需申请额外许可。如果分发 Oink 或基于它修改的版本，必须以同一许可证提供完整源码，保留原作者署名和许可声明，并标明所做的修改；按附加条款，也不得以 Oink 的名义推广衍生产品。仅供自己使用的修改、不对外分发时，没有这些义务。

## 许可证

本项目以 [GPL-3.0-only](LICENSE) 许可证发布，并附有[附加条款](LICENSE-ADDITIONAL-TERMS.md)。
