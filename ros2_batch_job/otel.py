# Copyright 2026 Open Source Robotics Foundation, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
OpenTelemetry traces of a CI job, written as OTLP JSON files.

Installs colcon-opentelemetry next to the workspace and puts it on
PYTHONPATH, so colcon writes a trace of each build and test into
<workspace>/log/<verb>_<time>/otel. This module adds one trace for the whole
job, with a span per phase (repository import, colcon build, colcon test,
...) in <workspace>/log/otel_job, and passes TRACEPARENT to colcon so its
spans nest under the phase that runs it. At the end of the job the files
are compressed with gzip (a full run's logs shrink from about 165 MB to
10 MB) for the job to archive; colcon-otel-replay reads them as they are.
log/otel_job/report.md summarizes the run: phase and package times, the
critical path, failures, flaky tests and ccache misses by package.

Nothing here may fail the build: any error disables the tracing.
"""

import atexit
import glob
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse

from .util import info

COLCON_OPENTELEMETRY = (
    'colcon-opentelemetry @ git+https://github.com/mjcarroll/'
    'colcon-opentelemetry@ddb11437c5e46f659f273d999b23ea4c21bfb9d5')

# Wheels only: no builds on images with old setuptools. The OTLP network
# exporters are left out, nothing on the farm receives OTLP yet.
WHEELS = (
    'opentelemetry-api==1.46.2',
    'opentelemetry-sdk==1.46.2',
    'opentelemetry-semantic-conventions==0.67b2',
    'opentelemetry-exporter-otlp-proto-common==1.46.2',
    'opentelemetry-proto==1.46.2',
    'protobuf>=5,<8',
    'typing_extensions>=4.5',
)

_state = {}
_log_dir = []


def setup(workspace, attributes=None):
    """Install colcon-opentelemetry and start the job trace."""
    target = os.path.abspath(os.path.join(workspace, '.colcon_otel'))
    try:
        pip = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
               '--no-warn-script-location', '--target', target, '--no-deps']
        subprocess.run(pip + ['--only-binary', ':all:'] + list(WHEELS), check=True)
        subprocess.run(pip + [COLCON_OPENTELEMETRY], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        info('colcon-opentelemetry not installed, no traces: {0}', fargs=(e,))
        return
    _log_dir[:] = [os.path.abspath(os.path.join(workspace, 'log'))]
    sys.path.insert(0, target)
    os.environ['PYTHONPATH'] = os.pathsep.join(
        [target] + [p for p in [os.environ.get('PYTHONPATH')] if p])
    os.environ['COLCON_OTEL_CCACHE'] = '1'
    _label_origin()
    try:
        _start(os.path.join(_log_dir[0], 'otel_job'), attributes or {})
    except Exception as e:  # noqa: B902
        info('OpenTelemetry job trace disabled: {0}', fargs=(e,))
        _state.clear()


# Written by the job's Groovy step into the Jenkins workspace: the root of
# this repository
ORIGIN_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'otel_origin.json')


def origin_attributes(path=ORIGIN_FILE):
    """Return resource attributes for what started the build."""
    try:
        with open(path, encoding='utf-8') as f:
            origin = json.load(f)
    except (OSError, ValueError):
        return {}
    attributes = {
        'ci.trigger': origin.get('trigger'),
        'ci.started_by': origin.get('started_by'),
        'ci.user': origin.get('user'),
        'ci.repos_url': origin.get('repos_url'),
        'ci.supplemental_repos_url': origin.get('supplemental_repos_url'),
        'ci.test_branch': origin.get('test_branch'),
        'ci.scripts_branch': origin.get('scripts_branch'),
    }
    upstream = origin.get('upstream') or []
    if upstream:
        # The build that started this one, usually ci_launcher
        attributes.update({
            'ci.upstream.job': upstream[0].get('job'),
            'ci.upstream.run.id': upstream[0].get('number'),
            'ci.upstream.url': upstream[0].get('url'),
        })
    return {k: str(v) for k, v in attributes.items() if v not in (None, '')}


def _label_origin():
    # Through OTEL_RESOURCE_ATTRIBUTES, colcon's traces carry them as well
    attributes = origin_attributes()
    if not attributes:
        return
    items = [os.environ['OTEL_RESOURCE_ATTRIBUTES']] \
        if os.environ.get('OTEL_RESOURCE_ATTRIBUTES') else []
    items += ['{0}={1}'.format(k, urllib.parse.quote(v, safe=''))
              for k, v in sorted(attributes.items())]
    os.environ['OTEL_RESOURCE_ATTRIBUTES'] = ','.join(items)


def _start(directory, attributes):
    from colcon_opentelemetry.file_exporter import FileSpanExporter
    from colcon_opentelemetry.resource import resource_attributes
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    resource = dict(resource_attributes())
    resource['service.name'] = 'ros2-ci'
    provider = TracerProvider(resource=Resource.create(resource), shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(FileSpanExporter(directory)))
    tracer = provider.get_tracer('ros2_batch_job')
    root = tracer.start_span('ros2_batch_job', attributes={
        k: v for k, v in attributes.items() if v not in (None, '', [])})
    _state.update(
        provider=provider, tracer=tracer, root=root, phases={},
        trace=trace, propagator=TraceContextTextMapPropagator())
    _export_parent(root)
    info('OpenTelemetry trace {0} (files in log/otel_job and log/*/otel)',
         fargs=(format(root.get_span_context().trace_id, '032x'),))
    atexit.register(finish, None)


def _export_parent(span):
    carrier = {}
    _state['propagator'].inject(
        carrier, context=_state['trace'].set_span_in_context(span))
    os.environ['TRACEPARENT'] = carrier['traceparent']


def begin(name):
    """Start a phase span; colcon runs started now nest under it."""
    if not _state:
        return
    try:
        span = _state['tracer'].start_span(
            name, context=_state['trace'].set_span_in_context(_state['root']))
        _state['phases'][name] = span
        _export_parent(span)
    except Exception:  # noqa: B902
        pass


def end(name, rc=None):
    """End a phase span."""
    if not _state:
        return
    span = _state['phases'].pop(name, None)
    if span is None:
        return
    try:
        if rc is not None:
            span.set_attribute('process.exit.code', int(rc))
            if rc:
                span.set_status(_state['trace'].Status(_state['trace'].StatusCode.ERROR))
        span.end()
        _export_parent(_state['root'])
    except Exception:  # noqa: B902
        pass


def finish(rc):
    """End the job trace; open phases mean the job stopped inside them."""
    if not _state:
        compress()
        return
    state = dict(_state)
    _state.clear()
    try:
        trace = state['trace']
        now = time.time_ns()
        for span in state['phases'].values():
            span.set_attribute('ci.still_running', True)
            span.set_status(trace.Status(trace.StatusCode.ERROR, 'job ended in this phase'))
            span.end(end_time=now)
        root = state['root']
        if rc is not None:
            root.set_attribute('process.exit.code', int(rc))
        if rc is None or rc:
            root.set_status(trace.Status(trace.StatusCode.ERROR))
        root.end(end_time=now)
        state['provider'].shutdown()
    except Exception:  # noqa: B902
        pass
    write_report()
    compress()


def write_report():
    """Write and print a Markdown summary of the job's traces."""
    if not _log_dir:
        return
    path = os.path.join(_log_dir[0], 'otel_job', 'report.md')
    try:
        from colcon_opentelemetry import report
        os.makedirs(os.path.dirname(path), exist_ok=True)
        report.main([_log_dir[0], '-o', path])
        with open(path) as f:
            text = f.read()
    except (Exception, SystemExit) as e:  # noqa: B902
        info('No OpenTelemetry report: {0}', fargs=(e,))
        return
    print(text, flush=True)


def compress():
    """Replace the OTLP JSON files of a job with gzip compressed copies."""
    if not _log_dir:
        return
    log_dir = _log_dir[0]
    paths = glob.glob(os.path.join(log_dir, '*', 'otel', '*.jsonl')) + \
        glob.glob(os.path.join(log_dir, 'otel_job', '*.jsonl'))
    # log/latest_build and friends are symlinks to the same directories
    for path in sorted({os.path.realpath(p) for p in paths}):
        try:
            with open(path, 'rb') as src, gzip.open(path + '.gz', 'wb') as dst:
                shutil.copyfileobj(src, dst)
            os.remove(path)
        except OSError as e:
            info('Could not compress {0}: {1}', fargs=(path, e))
