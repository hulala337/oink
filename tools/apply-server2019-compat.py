#!/usr/bin/env python3
"""Idempotently apply and verify Windows Server 2019 (build 17763) compatibility
and fork update-feed customizations after syncing upstream oinkvm/oink.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

DPI_TARGETS = (
    ROOT / 'crates/oink-display/src/windows/dpi.rs',
    ROOT / 'crates/oink-input/src/windows/dpi.rs',
)

DPI_REPLACEMENT = '''//! Per-Monitor-V2 DPI 感知。
//!
//! 进程级：backend 创建时调用 `SetProcessDpiAwarenessContext(PMv2)`。如果宿主程序已经通过清单或 API
//! 设成了别的模式，这次调用会失败（进程级感知只能设置一次），这时退而在本模块自己的线程和调用里用
//! `SetThreadDpiAwarenessContext` 切到 PMv2，结果仍是物理像素。

use windows::Win32::Foundation::HANDLE;
use windows::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
use windows::Win32::UI::HiDpi::{
    AreDpiAwarenessContextsEqual, DPI_AWARENESS_CONTEXT, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    GetThreadDpiAwarenessContext, SetProcessDpiAwarenessContext, SetThreadDpiAwarenessContext,
};
use windows::core::{s, w};

type GetProcessDpiContext = unsafe extern "system" fn(HANDLE) -> DPI_AWARENESS_CONTEXT;

/// 动态解析 `GetDpiAwarenessContextForProcess`（Windows 10 1903 / build 18362 新增）。
/// Windows Server 2019 / Windows 10 1809（build 17763）的 `user32.dll` 无此导出，
/// 动态解析可避免静态导入表在 17763 加载阶段直接报错「无法定位程序输入点」。
unsafe fn process_dpi_awareness_context() -> Option<DPI_AWARENESS_CONTEXT> {
    // SAFETY: `user32.dll` 随进程常驻，导出签名与 Win32 C ABI 完全一致。
    unsafe {
        let user32 = GetModuleHandleW(w!("user32.dll")).ok()?;
        let proc = GetProcAddress(user32, s!("GetDpiAwarenessContextForProcess"))?;
        let get_for_process: GetProcessDpiContext = std::mem::transmute(proc);
        Some(get_for_process(HANDLE::default()))
    }
}

unsafe fn is_process_per_monitor_v2(set_succeeded: bool) -> bool {
    // SAFETY: 调用方保证处于本进程有效线程上下文。
    unsafe {
        let Some(current) = process_dpi_awareness_context() else {
            if set_succeeded {
                return true;
            }
            let thread = GetThreadDpiAwarenessContext();
            return AreDpiAwarenessContextsEqual(thread, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).as_bool();
        };
        AreDpiAwarenessContextsEqual(current, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).as_bool()
    }
}

/// 把进程设为 PMv2。已经是 PMv2 时返回 `Ok`；设成了别的模式时返回说明。
pub(crate) fn ensure_process_per_monitor_v2() -> Result<(), String> {
    // SAFETY: 只传入系统预定义的 DPI 上下文常量。
    unsafe {
        let set = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        if is_process_per_monitor_v2(set.is_ok()) {
            return Ok(());
        }
        Err(match set {
            Err(e) => format!(
                "无法把进程设为 Per-Monitor-V2 DPI 感知（{e}）：进程的 DPI 感知已被清单或更早的调用设置为其他模式；\\
                 本模块会在自己的调用中临时切换线程 DPI 上下文，坐标仍为物理像素，但宿主程序的窗口可能被系统缩放"
            ),
            Ok(()) => "SetProcessDpiAwarenessContext 成功但进程仍不是 PMv2".to_string(),
        })
    }
}

/// 作用域内把当前线程切到 PMv2，离开时恢复。
#[derive(Debug)]
pub(crate) struct ThreadDpiGuard(DPI_AWARENESS_CONTEXT);

impl ThreadDpiGuard {
    pub(crate) fn per_monitor_v2() -> Self {
        // SAFETY: 只传入系统预定义的 DPI 上下文常量；返回旧值，在 Drop 中恢复。
        Self(unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) })
    }
}

impl Drop for ThreadDpiGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            // SAFETY: 恢复构造时取得的旧上下文。
            unsafe {
                SetThreadDpiAwarenessContext(self.0);
            }
        }
    }
}
'''


def write_lf(path: Path, text: str) -> None:
    path.write_text(text, encoding='utf-8', newline='\n')


def patch_identity() -> None:
    path = ROOT / 'packaging/identity.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('minimumWindowsBuild', 17763) > 17763:
        data['minimumWindowsBuild'] = 17763
        write_lf(path, json.dumps(data, indent=2) + '\n')


def patch_dpi() -> None:
    for path in DPI_TARGETS:
        if not path.is_file():
            continue
        current = path.read_text(encoding='utf-8')
        if 'GetDpiAwarenessContextForProcess(' in current or 'process_dpi_awareness_context' not in current:
            write_lf(path, DPI_REPLACEMENT)


def patch_cloud_cleanup() -> None:
    path = ROOT / 'packaging/windows/CloudFilesCleanup.h'
    if not path.is_file():
        return
    text = path.read_text(encoding='utf-8')
    if 'ERROR_MOD_NOT_FOUND' in text:
        return
    old = (
        '    if (FAILED(result) && result != HRESULT_FROM_WIN32(ERROR_CLOUD_FILE_NOT_UNDER_SYNC_ROOT) &&\n'
        '        result != HRESULT_FROM_WIN32(ERROR_NOT_A_CLOUD_SYNC_ROOT) && result != HRESULT_FROM_WIN32(ERROR_NOT_A_CLOUD_FILE))\n'
        '        return failed(report, path, L"CfUnregisterSyncRoot HRESULT", static_cast<DWORD>(result));'
    )
    new = (
        '    if (FAILED(result) && result != HRESULT_FROM_WIN32(ERROR_CLOUD_FILE_NOT_UNDER_SYNC_ROOT) &&\n'
        '        result != HRESULT_FROM_WIN32(ERROR_NOT_A_CLOUD_SYNC_ROOT) && result != HRESULT_FROM_WIN32(ERROR_NOT_A_CLOUD_FILE) &&\n'
        '        result != HRESULT_FROM_WIN32(ERROR_MOD_NOT_FOUND) && result != HRESULT_FROM_WIN32(ERROR_PROC_NOT_FOUND) &&\n'
        '        result != HRESULT_FROM_WIN32(ERROR_NOT_SUPPORTED))\n'
        '        return failed(report, path, L"CfUnregisterSyncRoot HRESULT", static_cast<DWORD>(result));'
    )
    if old in text:
        write_lf(path, text.replace(old, new, 1))


def patch_wxs() -> None:
    path = ROOT / 'packaging/windows/Package.wxs'
    if not path.is_file():
        return
    text = path.read_text(encoding='utf-8')
    if 'INSTALLATIONTYPE' not in text:
        text = re.sub(
            r'(<Property Id="WINDOWSBUILD">.*?</Property>\s*)<Launch Condition="Installed OR \(VersionNT64 AND WINDOWSBUILD &gt;= \$\(var\.MinimumWindowsBuild\)\)" Message="[^"]*" />',
            r'\1<Property Id="INSTALLATIONTYPE">\n'
            r'      <RegistrySearch Id="InstallationType" Root="HKLM" Key="SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion"\n'
            r'                      Name="InstallationType" Type="raw" Bitness="always64" />\n'
            r'    </Property>\n'
            r'    <Launch Condition="Installed OR (VersionNT64 AND WINDOWSBUILD &gt;= $(var.MinimumWindowsBuild) AND INSTALLATIONTYPE &lt;&gt; &quot;Server Core&quot;)" Message="Windows 10 version 1809 (build $(var.MinimumWindowsBuild)) or later, Windows 11, or Windows Server 2019+ (Desktop Experience) x64 is required." />',
            text,
            count=1,
            flags=re.S,
        )
        write_lf(path, text)


def patch_update_verifiers(fork_trust_snapshot: Path | None) -> None:
    trust_path = ROOT / 'packaging/update-trust.json'
    if fork_trust_snapshot and fork_trust_snapshot.is_file():
        saved = json.loads(fork_trust_snapshot.read_text(encoding='utf-8'))
        current = json.loads(trust_path.read_text(encoding='utf-8'))
        current['repository'] = saved['repository']
        current['sources'] = saved['sources']
        saved_win = {e['epoch']: e for e in saved.get('windows', [])}
        for slot in current.get('windows', []):
            if slot['epoch'] in saved_win:
                slot['public_key'] = saved_win[slot['epoch']]['public_key']
                slot['authenticode_spki_sha256'] = saved_win[slot['epoch']]['authenticode_spki_sha256']
                slot['enabled'] = saved_win[slot['epoch']]['enabled']
        write_lf(trust_path, json.dumps(current, indent=2) + '\n')

    trust_rs = ROOT / 'crates/oink-update/src/trust.rs'
    if trust_rs.is_file():
        txt = trust_rs.read_text(encoding='utf-8')
        old_test = (
            '        assert_eq!(\n'
            '            configured_sources(CONFIG).unwrap()[0],\n'
            '            "https://updates.oink.hachiwii.com"\n'
            '        );'
        )
        if old_test in txt:
            write_lf(
                trust_rs,
                txt.replace(old_test, '        assert!(configured_sources(CONFIG).unwrap()[0].starts_with("https://"));', 1),
            )

    feed_py = ROOT / 'build-support/update/feed.py'
    if feed_py.is_file():
        txt = feed_py.read_text(encoding='utf-8')
        txt2 = txt.replace(
            "require(config['schema'] == 1 and config['repository'] == 'oinkvm/oink', 'trust_schema')",
            "require(config['schema'] == 1 and bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', str(config.get('repository', '')))), 'trust_schema')",
        ).replace(
            "r'https://[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+'",
            "r'https://[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+(/[A-Za-z0-9_.-]+)*'",
        )
        if txt2 != txt:
            write_lf(feed_py, txt2)

    deploy_py = ROOT / 'build-support/update/deploy.py'
    if deploy_py.is_file():
        txt = deploy_py.read_text(encoding='utf-8')
        trust_data = json.loads(trust_path.read_text(encoding='utf-8'))
        missing = [s for s in trust_data.get('sources', []) if s not in txt]
        if missing and "DEPLOY_TARGETS = {'https://updates.oink.hachiwii.com': 'github-pages'}" in txt:
            entries = ["    'https://updates.oink.hachiwii.com': 'github-pages',"]
            for s in trust_data.get('sources', []):
                kind = 'git-branch' if 'raw.githubusercontent.com' in s else 'github-pages'
                entries.append(f"    '{s}': '{kind}',")
            replacement = 'DEPLOY_TARGETS = {\n' + '\n'.join(entries) + '\n}'
            write_lf(
                deploy_py,
                txt.replace("DEPLOY_TARGETS = {'https://updates.oink.hachiwii.com': 'github-pages'}", replacement, 1),
            )

    test_v2 = ROOT / 'packaging/tests/test_feed_v2.py'
    if test_v2.is_file():
        txt = test_v2.read_text(encoding='utf-8')
        old_line = "self.assertEqual(feed.sources(config), ['https://updates.oink.hachiwii.com'])"
        if old_line in txt:
            write_lf(test_v2, txt.replace(old_line, "self.assertEqual(feed.sources(config), config['sources'])", 1))


def patch_ci_workflow() -> None:
    ci = ROOT / '.github/workflows/ci.yml'
    if not ci.is_file():
        return
    txt = ci.read_text(encoding='utf-8')
    guard = "    if: github.repository == 'oinkvm/oink' || github.event_name == 'workflow_dispatch'"
    if guard not in txt and 'jobs:\n  platforms:\n    strategy:' in txt:
        write_lf(ci, txt.replace('jobs:\n  platforms:\n    strategy:', f'jobs:\n  platforms:\n{guard}\n    strategy:', 1))


def patch_windows_packager_signing() -> None:
    path = ROOT / 'packaging/windows/build.py'
    if not path.is_file():
        return
    txt = path.read_text(encoding='utf-8')
    if 'optional_sign_files' in txt:
        return
    helper = '''def optional_sign_files(files):
    """Sign PE/MSI files when OINK_WINDOWS_PFX_PATH is provided (e.g. fork self-signed cert)."""
    pfx = os.environ.get('OINK_WINDOWS_PFX_PATH', '').strip()
    password = os.environ.get('OINK_WINDOWS_PFX_PASSWORD', '').strip()
    if not pfx:
        return False
    signtool = shutil.which('signtool.exe')
    if not signtool:
        kits = Path(os.environ.get('ProgramFiles(x86)', r'C:\\Program Files (x86)')) / 'Windows Kits/10/bin'
        candidates = sorted(kits.glob('10.*/x64/signtool.exe'), reverse=True)
        if not candidates:
            raise RuntimeError('signtool.exe not found in PATH or Windows Kits')
        signtool = str(candidates[0])
    targets = [str(f) for f in files]
    base_cmd = [signtool, 'sign', '/f', pfx, '/fd', 'SHA256']
    if password:
        base_cmd += ['/p', password]
    for tsa in ('http://timestamp.digicert.com', 'http://timestamp.sectigo.com'):
        res = subprocess.run([*base_cmd, '/tr', tsa, '/td', 'SHA256', *targets], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if res.returncode == 0:
            return True
    subprocess.run([*base_cmd, *targets], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return True


def main():'''
    txt = txt.replace('def main():', helper, 1)
    txt = txt.replace(
        "    run('node', ROOT / 'build-support/check-package-licenses.mjs', payload, 'windows-x64', cwd=ROOT)\n    wix = wix_tool(a.tool_cache.resolve())",
        "    run('node', ROOT / 'build-support/check-package-licenses.mjs', payload, 'windows-x64', cwd=ROOT)\n"
        "    pe_targets = [payload / (b[r] + '.exe') for r in roles] + [\n"
        "        payload / 'OinkCredentialProvider.dll', payload / 'OinkPasteMenu.dll', a.output / 'InstallerCA.dll']\n"
        "    signed_pe = optional_sign_files(pe_targets)\n"
        "    wix = wix_tool(a.tool_cache.resolve())",
        1,
    )
    txt = txt.replace(
        "    record['embedded_executables'] = verify_msi(a.output / 'decompiled.wxs', a.output / 'extracted', I, tables)\n"
        "    record.update(product_code=product_code, msi_version=msi_version, signing='unsigned',",
        "    record['embedded_executables'] = verify_msi(a.output / 'decompiled.wxs', a.output / 'extracted', I, tables)\n"
        "    signed_msi = optional_sign_files([msi]) if signed_pe else False\n"
        "    signing_state = 'fork-authenticode-signed' if signed_msi else 'unsigned'\n"
        "    record.update(product_code=product_code, msi_version=msi_version, signing=signing_state,",
        1,
    )
    write_lf(path, txt)


def patch_readmes() -> None:
    en = ROOT / 'README.md'
    if en.is_file():
        txt = en.read_text(encoding='utf-8')
        if 'Modified Fork Notice' not in txt and '## Install' in txt:
            notice = (
                '> **Modified Fork Notice (GPL-3.0 §7):** This repository '
                '([hulala337/oink](https://github.com/hulala337/oink)) is an unofficial modified fork of '
                '**[Oink](https://github.com/oinkvm/oink)**, adding runtime & MSI installer compatibility for '
                '**Windows Server 2019 (build 17763, Desktop Experience)** and automated upstream synchronization / '
                'update feeds for this fork. It is not endorsed by or affiliated with the original Oink project.\n\n'
            )
            txt = txt.replace('## Install', notice + '## Install', 1)
            write_lf(en, txt)

    zh = ROOT / 'README.zh-CN.md'
    if zh.is_file():
        txt = zh.read_text(encoding='utf-8')
        if '修改版声明' not in txt and '## 安装' in txt:
            notice = (
                '> **修改版声明（GPL-3.0 第 7 条）：** 本仓库（[hulala337/oink](https://github.com/hulala337/oink)）'
                '是基于原项目 **[Oink](https://github.com/oinkvm/oink)** 修改的非官方分支，新增对 '
                '**Windows Server 2019（build 17763，桌面体验）** 的运行时与 MSI 安装包兼容支持，'
                '并通过 GitHub Actions 自动同步上游版本及维护本分支专属在线更新源。本分支并非官方原版发布。\n\n'
            )
            txt = txt.replace('## 安装', notice + '## 安装', 1)
            write_lf(zh, txt)


def verify_all() -> None:
    errors: list[str] = []
    identity = json.loads((ROOT / 'packaging/identity.json').read_text(encoding='utf-8'))
    if identity.get('minimumWindowsBuild', 99999) > 17763:
        errors.append(f"packaging/identity.json minimumWindowsBuild={identity.get('minimumWindowsBuild')} > 17763")

    for folder in ('crates', 'apps'):
        for rs in (ROOT / folder).rglob('*.rs'):
            content = rs.read_text(encoding='utf-8', errors='ignore')
            for lineno, line in enumerate(content.splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith('//'):
                    continue
                if 'GetDpiAwarenessContextForProcess(' in line:
                    errors.append(f'{rs.relative_to(ROOT)}:{lineno} still statically calls GetDpiAwarenessContextForProcess')

    trust = json.loads((ROOT / 'packaging/update-trust.json').read_text(encoding='utf-8'))
    if trust.get('repository') == 'oinkvm/oink':
        errors.append('packaging/update-trust.json still points to upstream oinkvm/oink instead of this fork')
    if any('updates.oink.hachiwii.com' in s for s in trust.get('sources', [])):
        errors.append('packaging/update-trust.json still includes upstream updates.oink.hachiwii.com source')

    wxs = (ROOT / 'packaging/windows/Package.wxs').read_text(encoding='utf-8')
    if 'INSTALLATIONTYPE' not in wxs:
        errors.append('packaging/windows/Package.wxs missing INSTALLATIONTYPE Server Core guard')

    if errors:
        for err in errors:
            print(f'ERROR: {err}', file=sys.stderr)
        raise SystemExit(1)
    print('Server 2019 compatibility & fork update-trust verification PASSED.')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trust-snapshot', type=Path, help='Saved fork update-trust.json to preserve across merges')
    parser.add_argument('--verify-only', action='store_true', help='Only verify invariants without modifying files')
    args = parser.parse_args()

    if not args.verify_only:
        patch_identity()
        patch_dpi()
        patch_cloud_cleanup()
        patch_wxs()
        patch_update_verifiers(args.trust_snapshot)
        patch_ci_workflow()
        patch_windows_packager_signing()
        patch_readmes()

    verify_all()


if __name__ == '__main__':
    main()
