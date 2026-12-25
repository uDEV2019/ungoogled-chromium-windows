#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Copyright (c) 2019 The ungoogled-chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""
ungoogled-chromium build script for Microsoft Windows
"""

import sys
import time
import argparse
import os
import re
import shutil
import subprocess
import ctypes
import importlib.util
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'ungoogled-chromium' / 'utils'))
import downloads
import domain_substitution
import prune_binaries
import patches
from _common import ENCODING, USE_REGISTRY, ExtractorEnum, get_logger
sys.path.pop(0)

from collections import defaultdict
from functools import reduce

_ROOT_DIR = Path(__file__).resolve().parent
_PATCH_BIN_RELPATH = Path('third_party/git/usr/bin/patch.exe')
_BUILD_TIMEOUT_EXIT_CODE = 124


class _BuildTimeout(Exception):
    """Raised when the CI build time limit is reached."""


def _get_vcvars_path(name='64'):
    """
    Returns the path to the corresponding vcvars*.bat path

    As of VS 2017, name can be one of: 32, 64, all, amd64_x86, x86_amd64
    """
    vswhere_exe = '%ProgramFiles(x86)%\\Microsoft Visual Studio\\Installer\\vswhere.exe'
    result = subprocess.run(
        '"{}" -products * -prerelease -latest -property installationPath'.format(vswhere_exe),
        shell=True,
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True)
    vcvars_path = Path(result.stdout.strip(), 'VC/Auxiliary/Build/vcvars{}.bat'.format(name))
    if not vcvars_path.exists():
        raise RuntimeError(
            'Could not find vcvars batch script in expected location: {}'.format(vcvars_path))
    return vcvars_path


def _run_build_process(*args, **kwargs):
    """
    Runs the subprocess with the correct environment variables for building
    """
    # Add call to set VC variables
    cmd_input = ['call "%s" >nul' % _get_vcvars_path()]
    cmd_input.append('set DEPOT_TOOLS_WIN_TOOLCHAIN=0')
    cmd_input.append(' '.join(map('"{}"'.format, args)))
    cmd_input.append('exit\n')
    subprocess.run(('cmd.exe', '/k'),
                   input='\n'.join(cmd_input),
                   check=True,
                   encoding=ENCODING,
                   **kwargs)


def _run_build_process_timeout(*args, timeout):
    """
    Runs the subprocess with the correct environment variables for building
    """
    # Add call to set VC variables
    cmd_input = ['call "%s" >nul' % _get_vcvars_path()]
    cmd_input.append('set DEPOT_TOOLS_WIN_TOOLCHAIN=0')
    cmd_input.append(' '.join(map('"{}"'.format, args)))
    cmd_input.append('exit\n')
    with subprocess.Popen(('cmd.exe', '/k'), encoding=ENCODING, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) as proc:
        proc.stdin.write('\n'.join(cmd_input))
        proc.stdin.close()
        try:
            proc.wait(timeout)
            if proc.returncode != 0:
                raise RuntimeError('Build failed!')
        except subprocess.TimeoutExpired:
            print('Sending keyboard interrupt')
            for _ in range(3):
                ctypes.windll.kernel32.GenerateConsoleCtrlEvent(1, proc.pid)
                time.sleep(1)
            try:
                proc.wait(10)
            except:
                proc.kill()
            raise _BuildTimeout


def _make_tmp_paths():
    """Creates TMP and TEMP variable dirs so ninja won't fail"""
    tmp_path = Path(os.environ['TMP'])
    if not tmp_path.exists():
        tmp_path.mkdir()
    tmp_path = Path(os.environ['TEMP'])
    if not tmp_path.exists():
        tmp_path.mkdir()


def main():
    """CLI Entrypoint"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--disable-ssl-verification',
        action='store_true',
        help='Disables SSL verification for downloading')
    parser.add_argument(
        '--7z-path',
        dest='sevenz_path',
        default=USE_REGISTRY,
        help=('Command or path to 7-Zip\'s "7z" binary. If "_use_registry" is '
              'specified, determine the path from the registry. Default: %(default)s'))
    parser.add_argument(
        '--winrar-path',
        dest='winrar_path',
        default=USE_REGISTRY,
        help=('Command or path to WinRAR\'s "winrar.exe" binary. If "_use_registry" is '
              'specified, determine the path from the registry. Default: %(default)s'))
    parser.add_argument(
        '-j',
        type=int,
        dest='thread_count',
        help=('Number of CPU threads to use for compiling'))
    parser.add_argument(
        '--ci',
        action='store_true'
    )
    parser.add_argument(
        '--x86',
        action='store_true'
    )
    parser.add_argument(
        '--arm',
        action='store_true'
    )
    parser.add_argument(
        '--tarball',
        action='store_true'
    )
    args = parser.parse_args()

    # Set common variables
    source_tree = _ROOT_DIR / 'build' / 'src'
    downloads_cache = _ROOT_DIR / 'build' / 'download_cache'

    if not args.ci or not (source_tree / 'BUILD.gn').exists():
        # Setup environment
        source_tree.mkdir(parents=True, exist_ok=True)
        downloads_cache.mkdir(parents=True, exist_ok=True)
        _make_tmp_paths()

        # Extractors
        extractors = {
            ExtractorEnum.SEVENZIP: args.sevenz_path,
            ExtractorEnum.WINRAR: args.winrar_path,
        }

        # Prepare source folder
        if args.tarball:
            # Download chromium tarball
            get_logger().info('Downloading chromium tarball...')
            download_info = downloads.DownloadInfo([_ROOT_DIR / 'ungoogled-chromium' / 'downloads.ini'])
            downloads.retrieve_downloads(download_info, downloads_cache, None, True, args.disable_ssl_verification)
            try:
                downloads.check_downloads(download_info, downloads_cache, None)
            except downloads.HashMismatchError as exc:
                get_logger().error('File checksum does not match: %s', exc)
                exit(1)

            # Unpack chromium tarball
            get_logger().info('Unpacking chromium tarball...')
            downloads.unpack_downloads(download_info, downloads_cache, None, source_tree, extractors)
        else:
            # Clone sources
            subprocess.run([sys.executable, str(Path('ungoogled-chromium', 'utils', 'clone.py')), '-o', 'build\\src', '-p', 'win32' if args.x86 else 'win-arm64' if args.arm else 'win64'], check=True)

        # Retrieve windows downloads
        get_logger().info('Downloading required files...')
        download_info_win = downloads.DownloadInfo([_ROOT_DIR / 'downloads.ini'])
        downloads.retrieve_downloads(download_info_win, downloads_cache, None, True, args.disable_ssl_verification)
        try:
            downloads.check_downloads(download_info_win, downloads_cache, None)
        except downloads.HashMismatchError as exc:
            get_logger().error('File checksum does not match: %s', exc)
            exit(1)

        # Prune binaries
        pruning_list = (_ROOT_DIR / 'ungoogled-chromium' / 'pruning.list') if args.tarball else (_ROOT_DIR / 'pruning.list')
        unremovable_files = prune_binaries.prune_files(
            source_tree,
            pruning_list.read_text(encoding=ENCODING).splitlines()
        )
        if unremovable_files:
            get_logger().error('Files could not be pruned: %s', unremovable_files)
            parser.exit(1)

        # Unpack downloads
        DIRECTX = source_tree / 'third_party' / 'microsoft_dxheaders' / 'src'
        ESBUILD = source_tree / 'third_party' / 'devtools-frontend' / 'src' / 'third_party' / 'esbuild'
        if DIRECTX.exists():
            shutil.rmtree(DIRECTX)
            DIRECTX.mkdir()
        if ESBUILD.exists():
            shutil.rmtree(ESBUILD)
            ESBUILD.mkdir()
        get_logger().info('Unpacking downloads...')
        downloads.unpack_downloads(download_info_win, downloads_cache, None, source_tree, extractors)

        # Apply patches
        # First, ungoogled-chromium-patches
        patches.apply_patches(
            patches.generate_patches_from_series(_ROOT_DIR / 'ungoogled-chromium' / 'patches', resolve=True),
            source_tree,
            patch_bin_path=(source_tree / _PATCH_BIN_RELPATH)
        )
        # Then Windows-specific patches
        patches.apply_patches(
            patches.generate_patches_from_series(_ROOT_DIR / 'patches', resolve=True),
            source_tree,
            patch_bin_path=(source_tree / _PATCH_BIN_RELPATH)
        )

        # Substitute domains
        domain_substitution_list = (_ROOT_DIR / 'ungoogled-chromium' / 'domain_substitution.list') if args.tarball else (_ROOT_DIR / 'domain_substitution.list')
        domain_substitution.apply_substitution(
            _ROOT_DIR / 'ungoogled-chromium' / 'domain_regex.list',
            domain_substitution_list,
            source_tree,
            None
        )

    # Check if rust-toolchain folder has been populated
    HOST_CPU_IS_64BIT = sys.maxsize > 2**32
    RUST_DIR_DST = source_tree / 'third_party' / 'rust-toolchain'
    RUST_DIR_SRC64 = source_tree / 'third_party' / 'rust-toolchain-x64'
    RUST_DIR_SRC86 = source_tree / 'third_party' / 'rust-toolchain-x86'
    RUST_DIR_SRCARM = source_tree / 'third_party' / 'rust-toolchain-arm'
    RUST_DIR_SRC64_DEV = source_tree / 'third_party' / 'rust-toolchain-x64-dev'
    RUST_FLAG_FILE = RUST_DIR_DST / 'INSTALLED_VERSION'
    if not args.ci or not RUST_FLAG_FILE.exists():
        # Directories to copy from source to target folder
        DIRS_TO_COPY = ['bin', 'lib']

        # Loop over all source folders
        for rust_dir_src in [RUST_DIR_SRC64, RUST_DIR_SRC86, RUST_DIR_SRCARM]:
            # Loop over all dirs to copy
            for dir_to_copy in DIRS_TO_COPY:
                # Copy bin folder for host architecture
                if (dir_to_copy == 'bin') and (HOST_CPU_IS_64BIT != (rust_dir_src == RUST_DIR_SRC64)):
                    continue

                # Create target dir
                target_dir = RUST_DIR_DST / dir_to_copy
                if not os.path.isdir(target_dir):
                    os.makedirs(target_dir)

                # Loop over all subfolders of the rust source dir
                for cp_src in rust_dir_src.glob(f'*/{dir_to_copy}/*'):
                    cp_dst = target_dir / cp_src.name
                    if cp_src.is_dir():
                        shutil.copytree(cp_src, cp_dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(cp_src, cp_dst)

        # Add rustc-dev (rustc_private crates for the x64 host, needed by Crubit)
        for cp_src in RUST_DIR_SRC64_DEV.glob('*/lib/*'):
            shutil.copytree(cp_src, RUST_DIR_DST / 'lib' / cp_src.name, dirs_exist_ok=True)

        # Generate version file
        with open(RUST_FLAG_FILE, 'w') as f:
            subprocess.run([source_tree / 'third_party' / 'rust-toolchain-x64' / 'rustc' / 'bin' / 'rustc.exe', '--version'], stdout=f)

    if not args.ci or not (source_tree / 'out/Default').exists():
        # Output args.gn
        (source_tree / 'out/Default').mkdir(parents=True)
        gn_flags = (_ROOT_DIR / 'ungoogled-chromium' / 'flags.gn').read_text(encoding=ENCODING)
        gn_flags += '\n'
        windows_flags = (_ROOT_DIR / 'flags.windows.gn').read_text(encoding=ENCODING)
        if args.x86:
            windows_flags = windows_flags.replace('x64', 'x86')
            windows_flags += '\nv8_enable_drumbrake=false\n'
        elif args.arm:
            windows_flags = windows_flags.replace('x64', 'arm64')
        if args.tarball:
            windows_flags += '\nchrome_pgo_phase=0\n'
        # Point V8 metagen at the local libclang and Python cindex bindings
        clang_spec = importlib.util.find_spec('clang')
        if clang_spec is None or not clang_spec.submodule_search_locations:
            get_logger().error('Python clang bindings not found. Install them with: pip install clang')
            sys.exit(1)
        libclang_so = source_tree / 'third_party' / 'llvm-build' / 'Release+Asserts' / 'bin' / 'libclang.dll'
        libclang_bindings_dir = Path(list(clang_spec.submodule_search_locations)[0]).parent
        windows_flags += f'\nv8_metagen_libclang_so="{libclang_so.resolve().as_posix()}"\n'
        windows_flags += f'v8_metagen_libclang_bindings_dir="{libclang_bindings_dir.resolve().as_posix()}"\n'
        gn_flags += windows_flags
        (source_tree / 'out/Default/args.gn').write_text(gn_flags, encoding=ENCODING)

    # Enter source tree to run build commands
    os.chdir(source_tree)

    if not args.ci or not os.path.exists('out\\Default\\gn.exe'):
        # Run GN bootstrap
        _run_build_process(
            sys.executable, 'tools\\gn\\bootstrap\\bootstrap.py', '-o', 'out\\Default\\gn.exe',
            '--skip-generate-buildfiles')

        # Run gn gen
        _run_build_process('out\\Default\\gn.exe', 'gen', 'out\\Default', '--fail-on-unused-args')

    if not args.ci or not os.path.exists('third_party\\rust-toolchain\\bin\\bindgen.exe'):
        # Build bindgen
        _run_build_process(
            sys.executable,
            'tools\\rust\\build_bindgen.py', '--skip-test')

    # Build Crubit's cc_bindings_from_rs and rs_bindings_from_cc (rust_crubit_root in flags.windows.gn)
    CRUBIT_ROOT = Path('third_party', 'rust-toolchain', 'crubit')
    CRUBIT_CC_FROM_RS_EXE = CRUBIT_ROOT / 'bin' / 'cc_bindings_from_rs.exe'
    CRUBIT_RS_FROM_CC_EXE = CRUBIT_ROOT / 'bin' / 'rs_bindings_from_cc.exe'
    if not args.ci or not CRUBIT_CC_FROM_RS_EXE.exists() or not CRUBIT_RS_FROM_CC_EXE.exists():
        crubit_src = CRUBIT_ROOT / 'lib' / 'third_party' / 'crubit'

        crubit_patches = [
            # Fix explicit DenseMap initialization across all headers under rs_bindings_from_cc
            ('rs_bindings_from_cc/**/*.h', r'(?m)^([ \t]+llvm::DenseMap<[^;]+?>\s+\w+)(?:\s*=\s*\{\})?\s*;', r'\1{};'),
            # Fix explicit DenseMap default argument (generate_bindings_and_metadata.h:42)
            ('rs_bindings_from_cc/generate_bindings_and_metadata.h', r'(virtual_headers_contents_for_testing)\s*=\s*\{\}\s*\)', r'\1 = decltype(\1)())'),
            # Fix Clang API mismatch (macro_constants.cc:358)
            ('rs_bindings_from_cc/macro_constants.cc', r'expr->isCXX11ConstantExpr\(ast_context, value\)', r'expr->isCXX11ConstantExpr(ast_context, &value)'),
            # Fix missing RetainCommentsFromSystemHeaders on older clang::CommentOptions (importer.cc:1571)
            ('rs_bindings_from_cc/importer.cc', r'comment_options\.RetainCommentsFromSystemHeaders', 'false'),
            # Fix non-static ASTContext::isPFPField in older Clang headers (function.cc:400, 484)
            ('rs_bindings_from_cc/importers/function.cc', r'clang::ASTContext::isPFPField\((\w+)\)', r'\1->getASTContext().isPFPField(\1)'),
            # Fix rustc_middle API change (terminator() method -> terminator field)
            ('cc_bindings_from_rs/generate_bindings/generate_function.rs', r'bb\.terminator\(\)\.kind', 'bb.terminator.kind'),
        ]

        file_rules = defaultdict(list)
        for glob_pat, pattern, repl in crubit_patches:
            rx = re.compile(pattern)
            for f in filter(Path.is_file, crubit_src.glob(glob_pat)):
                file_rules[f].append((rx, repl))

        for f, rules in file_rules.items():
            if (patched := reduce(lambda s, r: r[0].sub(r[1], s), rules, text := f.read_text(encoding=ENCODING))) != text:
                f.write_text(patched, encoding=ENCODING)

        rust_bin = Path('third_party', 'rust-toolchain', 'bin').resolve()
        llvm_root = Path('third_party', 'llvm-build', 'Release+Asserts').resolve()
        llvm_bin = llvm_root / 'bin'
        clang_cl = llvm_bin / 'clang-cl.exe'
        lld_link = llvm_bin / 'lld-link.exe'
        crubit_target = Path('out', 'crubit').resolve()

        # Windows Crubit setup: use clang-cl, lld-link, deprecation suppression, and static CRT
        base_rustflags = f'-Clinker={lld_link} -Ctarget-feature=+crt-static'
        base_cxxflags = '/D_CRT_SECURE_NO_DEPRECATE'

        crubit_env = dict(os.environ)
        crubit_env['PATH'] = f"{rust_bin};{llvm_bin};{crubit_env.get('PATH', '')}"
        crubit_env['CC'] = str(clang_cl)
        crubit_env['CXX'] = str(clang_cl)
        crubit_env['CFLAGS'] = base_cxxflags
        crubit_env['CXXFLAGS'] = base_cxxflags
        crubit_env['RUSTC'] = str(rust_bin / 'rustc.exe')
        crubit_env['CARGO_HOME'] = str(crubit_target / 'cargo_home')
        crubit_env['LIBCLANG_PATH'] = str(llvm_bin)
        crubit_env['RUSTFLAGS'] = base_rustflags
        manifest_path = str((crubit_src / 'Cargo.toml').resolve())

        # first step: Build cc_bindings_from_rs
        if not args.ci or not CRUBIT_CC_FROM_RS_EXE.exists():
            _run_build_process(
                str(rust_bin / 'cargo.exe'), 'build', '--release', '--locked',
                '-p', 'cc_bindings_from_rs', '--bin', 'cc_bindings_from_rs',
                '--manifest-path', manifest_path,
                '--target-dir', str(crubit_target),
                env=crubit_env)
            CRUBIT_CC_FROM_RS_EXE.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(crubit_target / 'release' / 'cc_bindings_from_rs.exe', CRUBIT_CC_FROM_RS_EXE)

        # second step: Build rs_bindings_from_cc
        if not args.ci or not CRUBIT_RS_FROM_CC_EXE.exists():
            # Ensure LLVM/Clang static libs exist (required by status_sys / clang_sys)
            if not (llvm_root / 'lib').exists() or not (llvm_root / 'include').exists():
                _run_build_process(
                    sys.executable, 'tools\\clang\\scripts\\build.py',
                    '--without-android', '--without-fuchsia', '--skip-checkout')

            # Build Abseil statically via CMake using Chromium's bundled third_party/abseil-cpp
            absl_src = Path('third_party', 'abseil-cpp').resolve()
            absl_build = crubit_target / 'absl-build'
            absl_install = crubit_target / 'absl-install'
            if not (absl_install / 'lib').exists():
                absl_build.mkdir(parents=True, exist_ok=True)
                _run_build_process(
                    'cmake', '-G', 'Ninja',
                    f'-DCMAKE_MAKE_PROGRAM={Path("third_party/ninja/ninja.exe").resolve()}',
                    f'-DCMAKE_C_COMPILER={clang_cl}',
                    f'-DCMAKE_CXX_COMPILER={clang_cl}',
                    '-DCMAKE_BUILD_TYPE=Release',
                    '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded',
                    '-DABSL_MSVC_STATIC_RUNTIME=ON',
                    '-DABSL_PROPAGATE_CXX_STD=ON',
                    '-DCMAKE_CXX_STANDARD=20',
                    f'-DCMAKE_INSTALL_PREFIX={absl_install}',
                    str(absl_src),
                    cwd=str(absl_build))
                _run_build_process('cmake', '--build', '.', '--target', 'install', cwd=str(absl_build))

            # Build zlib.lib directly via clang-cl & llvm-lib (LLVMSupport requires standard unprefixed zlib symbols)
            zlib_src = Path('third_party', 'zlib').resolve()
            zlib_build = crubit_target / 'zlib-build'
            chromeconf_override = zlib_build / 'chromeconf.h'
            marker = '/* unprefixed-copied */'
            if not (zlib_build / 'zlib.lib').exists() or not chromeconf_override.exists() or marker not in chromeconf_override.read_text(encoding=ENCODING):
                shutil.rmtree(zlib_build, ignore_errors=True)
                zlib_build.mkdir(parents=True, exist_ok=True)
                for h_file in zlib_src.glob('*.h'):
                    shutil.copy2(h_file, zlib_build / h_file.name)
                chromeconf_override.write_text(f'{marker}\n', encoding=ENCODING)
                zlib_c_files = []
                for c_file in zlib_src.glob('*.c'):
                    if (
                        not c_file.name.startswith((
                            'gz', 'infback', 'example', 'minigzip',
                            'cpu_features', 'crc_folding', 'adler32_simd',
                            'crc32_simd', 'inflate_chunk_simd'
                        ))
                        and '_simd' not in c_file.name
                    ):
                        dst_c = zlib_build / c_file.name
                        shutil.copy2(c_file, dst_c)
                        zlib_c_files.append(dst_c.name)
                _run_build_process(
                    str(clang_cl), '/c', '/O2', '/MT',
                    '/DNO_GZCOMPRESS', '/DNO_GZIP',
                    '/D_CRT_SECURE_NO_DEPRECATE',
                    f'/I{zlib_build}', f'/I{zlib_src}',
                    *zlib_c_files,
                    cwd=str(zlib_build))
                _run_build_process(
                    str(llvm_bin / 'llvm-lib.exe'), '/OUT:zlib.lib', '*.obj',
                    cwd=str(zlib_build))

            # Build zstd.lib directly via clang-cl & llvm-lib (LLVMSupport requires zstd symbols)
            zstd_src = Path('third_party', 'zstd', 'src', 'lib').resolve()
            zstd_build = crubit_target / 'zstd-build'
            if not (zstd_build / 'zstd.lib').exists():
                shutil.rmtree(zstd_build, ignore_errors=True)
                zstd_build.mkdir(parents=True, exist_ok=True)
                zstd_c_files = [
                    f for f in zstd_src.rglob('*.c')
                    if 'deprecated' not in f.parts and 'legacy' not in f.parts
                ]
                _run_build_process(
                    str(clang_cl), '/c', '/O2', '/MT',
                    '/DZSTD_DISABLE_ASM', '/D_CRT_SECURE_NO_DEPRECATE',
                    f'/I{zstd_src}', f'/I{zstd_src / "common"}',
                    *map(str, zstd_c_files),
                    cwd=str(zstd_build))
                _run_build_process(
                    str(llvm_bin / 'llvm-lib.exe'), '/OUT:zstd.lib', '*.obj',
                    cwd=str(zstd_build))

            # Build libxml2 directly via clang-cl & llvm-lib (for LLVM static linking)
            libxml_src = Path('third_party', 'libxml', 'src').resolve()
            libxml_win = Path('third_party', 'libxml', 'win32').resolve()
            libxml_build = crubit_target / 'libxml-build'
            if not (libxml_build / 'libxml2s.lib').exists():
                shutil.rmtree(libxml_build, ignore_errors=True)
                (libxml_build / 'libxml').mkdir(parents=True, exist_ok=True)
                xmlversion = (libxml_win / 'include' / 'libxml' / 'xmlversion.h').read_text(encoding='utf-8')
                xmlversion = xmlversion.replace('#define LIBXML_ICU_ENABLED', '/* #undef LIBXML_ICU_ENABLED */')
                (libxml_build / 'libxml' / 'xmlversion.h').write_text(xmlversion, encoding='utf-8')
                libxml_c_files = [
                    f for f in libxml_src.glob('*.c')
                    if not f.name.startswith(('test', 'run', 'xmllint', 'xmlcatalog', 'lintmain'))
                ]
                _run_build_process(
                    str(clang_cl), '/c', '/O2', '/MT',
                    '/DLIBXML_STATIC', '/D_CRT_SECURE_NO_DEPRECATE',
                    f'/I{libxml_build}', f'/I{libxml_win}',
                    f'/I{libxml_win / "include"}', f'/I{libxml_src / "include"}',
                    *map(str, libxml_c_files),
                    cwd=str(libxml_build))
                _run_build_process(
                    str(llvm_bin / 'llvm-lib.exe'), '/OUT:libxml2s.lib', '*.obj',
                    cwd=str(libxml_build))

            rs_env = dict(crubit_env)
            rs_env['CLANG_INCLUDE_PATH'] = str(llvm_root / 'include')
            rs_env['CLANG_LIB_STATIC_PATH'] = str(llvm_root / 'lib')
            rs_env['ABSL_INCLUDE_PATH'] = str(absl_install / 'include')
            rs_env['ABSL_LIB_STATIC_PATH'] = str(absl_install / 'lib')
            rs_cxxflags = (
                f'{base_cxxflags} /I{zlib_src} /I{zlib_build} '
                '-DCRUBIT_LLVM_DEV_DATE=20260715 -DCLANG_BUILD_STATIC -DLLVM_BUILD_STATIC'
            )
            rs_env['CFLAGS'] = rs_cxxflags
            rs_env['CXXFLAGS'] = rs_cxxflags
            rs_env['RUSTFLAGS'] = (
                f'{base_rustflags} '
                f'-Clink-arg=/LIBPATH:{zlib_build} '
                f'-Clink-arg=/LIBPATH:{zstd_build} '
                f'-Clink-arg=/LIBPATH:{libxml_build} '
                '-Clink-arg=libxml2s.lib '
                '-Clink-arg=zlib.lib '
                '-Clink-arg=zstd.lib '
                '-Clink-arg=version.lib '
                '-Clink-arg=advapi32.lib '
                '-Clink-arg=shell32.lib '
                '-Clink-arg=ole32.lib '
                '-Clink-arg=uuid.lib '
                '-Clink-arg=ws2_32.lib '
                '-Clink-arg=ntdll.lib '
                '-Clink-arg=psapi.lib '
                '-Clink-arg=dbghelp.lib '
                '-Clink-arg=/NODEFAULTLIB:msvcrt.lib '
                '-Clink-arg=/NODEFAULTLIB:msvcrtd.lib'
            )

            _run_build_process(
                str(rust_bin / 'cargo.exe'), 'build', '--release', '--locked',
                '-p', 'rs_bindings_from_cc', '--bin', 'rs_bindings_from_cc',
                '--manifest-path', manifest_path,
                '--target-dir', str(crubit_target),
                env=rs_env)
            CRUBIT_RS_FROM_CC_EXE.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(crubit_target / 'release' / 'rs_bindings_from_cc.exe', CRUBIT_RS_FROM_CC_EXE)

        # Windows has no rpath: put rustc_driver-*.dll and libclang.dll next to the exes
        for dll in rust_bin.glob('*.dll'):
            shutil.copy2(dll, CRUBIT_ROOT / 'bin' / dll.name)
        for dll in llvm_bin.glob('*.dll'):
            shutil.copy2(dll, CRUBIT_ROOT / 'bin' / dll.name)

        subprocess.run([str(CRUBIT_CC_FROM_RS_EXE), '--help'], stdout=subprocess.DEVNULL, check=True)
        subprocess.run([str(CRUBIT_RS_FROM_CC_EXE), '--help'], stdout=subprocess.DEVNULL, check=True)

    # Ninja commandline
    ninja_commandline = ['third_party\\ninja\\ninja.exe']
    if args.thread_count is not None:
        ninja_commandline.append('-j')
        ninja_commandline.append(args.thread_count)
    ninja_commandline.append('-C')
    ninja_commandline.append('out\\Default')
    ninja_commandline.append('chrome')
    ninja_commandline.append('chromedriver')
    ninja_commandline.append('mini_installer')

    # Run ninja
    if args.ci:
        _run_build_process_timeout(*ninja_commandline, timeout=4.5*60*60)
        # package
        os.chdir(_ROOT_DIR)
        subprocess.run([sys.executable, 'package.py', '--cpu-arch', '32bit' if args.x86 else 'arm' if args.arm else '64bit'])
    else:
        _run_build_process(*ninja_commandline)


if __name__ == '__main__':
    try:
        main()
    except _BuildTimeout:
        sys.exit(_BUILD_TIMEOUT_EXIT_CODE)
