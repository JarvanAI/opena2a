"""Desktop and terminal setup front ends for the OpenA2A setup command."""

import argparse
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread
import webbrowser


WEB_URL = 'http://127.0.0.1:8765/'
ORCA_NOTE = 'Orca 仅用于编排，核心路由、Web 和 MCP 均可独立使用。'
TOOLS = {
    'orca': 'Orca',
    'agentsview': 'agentsview',
    'claude': 'Claude',
    'codex': 'Codex',
    'agy': 'Antigravity',
    'grok': 'Grok',
    'dsh': 'DSH',
}


def build_install_plan(*, init_config=True, register_mcp=False, install_service=False,
                       bundle=None, dry_run=False):
    """Translate setup choices into arguments for the shared CLI engine."""
    command = ['setup', '--apply', '--json', '--non-interactive']
    if not init_config:
        command.append('--no-init-config')
    if register_mcp:
        command.append('--register-mcp')
    if install_service:
        command.append('--install-service')
    if bundle is not None:
        command.extend(('--bundle', os.fspath(bundle)))
    if dry_run:
        command.append('--dry-run')
    return command


def _run_process(command, *, log=None):
    options = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'encoding': 'utf-8',
        'errors': 'replace',
        'env': {**os.environ, 'PYTHONIOENCODING': 'utf-8'},
    }
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    with subprocess.Popen(command, **options) as process:
        if log is None:
            stdout, stderr = process.communicate()
        else:
            lines = []

            def read_log():
                for line in process.stderr:
                    lines.append(line)
                    log(line.rstrip())

            reader = Thread(target=read_log)
            reader.start()
            stdout = process.stdout.read()
            reader.join()
            stderr = ''.join(lines)
        return subprocess.CompletedProcess(command, process.wait(), stdout, stderr)


def _request_setup(arguments, runner, log=None):
    python = Path(sys.executable)
    if os.name == 'nt' and python.name.lower() == 'pythonw.exe':
        python = python.with_name('python.exe')
    command = [str(python), '-m', 'opena2a', *arguments]
    try:
        result = runner(command, log=log)
    except OSError as error:
        return 2, None, str(error)
    payload = None
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            pass
    if not isinstance(payload, dict):
        diagnostic = result.stderr.strip() or 'Setup did not return a JSON object.'
        return result.returncode or 2, None, diagnostic
    diagnostic = None
    if result.returncode:
        error = payload.get('error')
        if isinstance(error, dict):
            error = error.get('code')
        diagnostic = result.stderr.strip() or str(error or f'Setup exited with code {result.returncode}.')
    return result.returncode, payload, diagnostic


def _probe_environment(runner):
    code, payload, error = _request_setup(['setup', '--probe', '--json'], runner)
    if code == 0 and not isinstance(payload.get('tools'), dict):
        return 2, None, 'Setup probe response is missing the tool inventory.'
    return code, payload, error


def run_setup_cli(plan=None, *, runner=_run_process, probe=None, log=None):
    """Run the setup engine and retain its probe, apply result, and exit status."""
    result = {}
    if probe is None:
        code, probe, error = _probe_environment(runner)
        if code:
            return code, {'error': error}
    result['probe'] = probe
    code, applied, error = _request_setup(plan if plan is not None else build_install_plan(), runner, log)
    if applied is not None:
        result['apply'] = applied
    if error is not None:
        result['error'] = error
    return code, result


def _probe_rows(probe):
    detected = probe['tools']
    for key in dict.fromkeys((*TOOLS, *detected)):
        reusable = detected.get(key, {}).get('reusable', False)
        yield TOOLS.get(key, key), '已安装并复用' if reusable else '未安装（可选）'


def format_probe_summary(probe):
    """Format the same dependency information shown in the desktop wizard."""
    return '\n'.join([*(f'{name}  {status}' for name, status in _probe_rows(probe)), ORCA_NOTE])


def _format_apply_summary(applied):
    fields = ('mode', 'applied', 'would_write', 'skipped_existing', 'backups',
              'bundle', 'service', 'verification')
    summary = {key: applied[key] for key in fields if key in applied}
    return json.dumps(summary, ensure_ascii=False, indent=2) if summary else ''


class WizardUnavailable(Exception):
    """The Tk interpreter or desktop display is unavailable."""


def launch_wizard(*, runner=_run_process, init_config=True, register_mcp=False,
                  install_service=False, bundle=None):
    """Show the environment probe, setup choices, and execution results."""
    try:
        import tkinter as tk
        from tkinter import filedialog, ttk
    except ImportError as error:
        raise WizardUnavailable(str(error)) from error
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise WizardUnavailable(str(error)) from error

    root.title('OpenA2A Setup Wizard')
    root.minsize(620, 420)
    root.geometry('700x470')
    page = ttk.Frame(root, padding=20)
    page.pack(fill='both', expand=True)
    exit_code = 0

    def heading(title):
        for widget in page.winfo_children():
            widget.destroy()
        ttk.Label(page, text=title, font=('TkDefaultFont', 15, 'bold')).pack(anchor='w', pady=(0, 12))

    def background(work, complete, append_log=None):
        events = Queue()

        def perform():
            events.put(('result', work(lambda line: events.put(('log', line)))))

        def update():
            while True:
                try:
                    kind, value = events.get_nowait()
                except Empty:
                    root.after(80, update)
                    return
                if kind == 'result':
                    complete(value)
                    return
                append_log(value)

        Thread(target=perform, daemon=True).start()
        root.after(80, update)

    def show_execution(probe, options):
        heading('3. 执行与验证')
        log_view = tk.Text(page, height=12, wrap='word', state='disabled')
        scrollbar = ttk.Scrollbar(page, orient='vertical', command=log_view.yview)
        log_view.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        log_view.pack(fill='both', expand=True)
        actions = ttk.Frame(page)
        actions.pack(fill='x', pady=(12, 0))
        open_web = ttk.Button(actions, text='打开 Web UI', command=lambda: webbrowser.open(WEB_URL), state='disabled')
        open_web.pack(side='left')
        done = ttk.Button(actions, text='完成', command=root.destroy, state='disabled')
        done.pack(side='right')
        root.protocol('WM_DELETE_WINDOW', root.bell)

        def append_log(line):
            log_view.configure(state='normal')
            log_view.insert('end', line + '\n')
            log_view.see('end')
            log_view.configure(state='disabled')

        def complete(outcome):
            nonlocal exit_code
            exit_code, result = outcome
            if 'error' in result:
                append_log(result['error'])
            if summary := _format_apply_summary(result.get('apply', {})):
                append_log('验证结果\n' + summary)
            if exit_code == 0:
                open_web.configure(state='normal')
            done.configure(state='normal')
            root.protocol('WM_DELETE_WINDOW', root.destroy)

        append_log('正在执行 OpenA2A setup…')
        background(
            lambda log: run_setup_cli(options, runner=runner, probe=probe, log=log),
            complete, append_log,
        )

    def show_options(probe):
        heading('2. 安装选项')
        init = tk.BooleanVar(value=init_config)
        mcp = tk.BooleanVar(value=register_mcp)
        service = tk.BooleanVar(value=install_service)
        bundle_path = tk.StringVar(value=os.fspath(bundle) if bundle is not None else '')
        for label, variable in (
            ('初始化配置目录', init),
            ('自动接入已检测客户端的 MCP', mcp),
            ('安装本机后台常驻服务', service),
        ):
            ttk.Checkbutton(page, text=label, variable=variable).pack(anchor='w', pady=4)

        def browse():
            chosen = filedialog.askopenfilename(
                parent=root, title='导入迁移包',
                filetypes=[('OpenA2A 迁移包', ('*.tar.gz', '*.zip'))],
            )
            if chosen:
                bundle_path.set(chosen)

        def apply():
            show_execution(probe, build_install_plan(
                init_config=init.get(), register_mcp=mcp.get(), install_service=service.get(),
                bundle=bundle_path.get() or None,
            ))

        ttk.Label(page, text='迁移包（可选）').pack(anchor='w', pady=(20, 4))
        picker = ttk.Frame(page)
        picker.pack(fill='x')
        ttk.Entry(picker, textvariable=bundle_path).pack(side='left', fill='x', expand=True)
        ttk.Button(picker, text='选择文件…', command=browse).pack(side='right', padx=(8, 0))
        ttk.Button(page, text='应用', command=apply).pack(side='right', anchor='s', pady=12)

    heading('1. 环境和依赖检测')
    status = ttk.Label(page, text='正在检测已安装的工具…')
    status.pack(anchor='w')

    def show_probe(outcome):
        nonlocal exit_code
        exit_code, probe, error = outcome
        if exit_code:
            status.configure(text=error, wraplength=580)
            ttk.Button(page, text='关闭', command=root.destroy).pack(side='bottom', anchor='e')
            return
        status.destroy()
        ttk.Label(page, text=ORCA_NOTE).pack(anchor='w', pady=(0, 8))
        table = ttk.Treeview(page, columns=('tool', 'status'), show='headings')
        table.heading('tool', text='工具')
        table.heading('status', text='状态')
        scrollbar = ttk.Scrollbar(page, orient='vertical', command=table.yview)
        table.configure(yscrollcommand=scrollbar.set)
        actions = ttk.Frame(page)
        actions.pack(side='bottom', fill='x', pady=(12, 0))
        ttk.Button(actions, text='下一步', command=lambda: show_options(probe)).pack(side='right')
        scrollbar.pack(side='right', fill='y')
        table.pack(fill='both', expand=True)
        for row in _probe_rows(probe):
            table.insert('', 'end', values=row)

    background(lambda _log: _probe_environment(runner), show_probe)
    root.mainloop()
    return exit_code


def main(argv=None, *, runner=_run_process):
    parser = argparse.ArgumentParser(description='OpenA2A Setup Wizard')
    parser.add_argument('--cli', action='store_true', help='run setup in the terminal')
    parser.add_argument('--non-interactive', action='store_true', help='run without prompts or windows')
    parser.add_argument('--no-init-config', dest='init_config', action='store_false',
                        help='skip configuration directory initialization')
    parser.add_argument('--register-mcp', action='store_true', help='register with detected MCP clients')
    parser.add_argument('--install-service', action='store_true', help='install the local background service')
    parser.add_argument('--bundle', type=Path, help='import an OpenA2A migration bundle')
    parser.add_argument('--dry-run', action='store_true', help='preview setup without changing files')
    parser.add_argument('--json', action='store_true', help='return setup results as JSON')
    args = parser.parse_args(argv)
    options = dict(init_config=args.init_config, register_mcp=args.register_mcp,
                   install_service=args.install_service, bundle=args.bundle)
    if not (args.cli or args.non_interactive or args.json or args.dry_run):
        try:
            return launch_wizard(runner=runner, **options)
        except WizardUnavailable as error:
            print(f'GUI unavailable, using CLI: {error}', file=sys.stderr)

    code, result = run_setup_cli(build_install_plan(dry_run=args.dry_run, **options), runner=runner)
    if args.json:
        print(json.dumps(result))
    else:
        if 'probe' in result:
            print(format_probe_summary(result['probe']))
        if summary := _format_apply_summary(result.get('apply', {})):
            print(summary)
        if 'error' in result:
            print(result['error'], file=sys.stderr)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
