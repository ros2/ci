# Copyright 2015 Open Source Robotics Foundation, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import subprocess

from ..batch_job import BatchJob
from ..util import log
from ..util import warn


class LinuxBatchJob(BatchJob):
    def __init__(self, args):
        self.args = args
        self.use_ccache = False
        # The BatchJob constructor will set self.run and self.python
        BatchJob.__init__(self)

    def pre(self):
        # Linux jobs are run on machines in the cloud
        # Assume machines won't crosstalk even if they have the same default ROS_DOMAIN_ID
        if 'ROS_DOMAIN_ID' not in os.environ:
            os.environ['ROS_DOMAIN_ID'] = '1'
        # Check for ccache's directory, as installed by apt-get or dnf
        ccache_exe_dirs = [
            d for d in ('/usr/lib/ccache', '/usr/lib64/ccache') if os.path.isdir(d)]
        if ccache_exe_dirs:
            ccache_exe_dir = ccache_exe_dirs[0]
            self.use_ccache = True
            os.environ['PATH'] = ccache_exe_dir + os.pathsep +\
                os.environ.get('PATH', '')
            # The RHEL image sets CMAKE_PREFIX_PATH=/usr, which CMake searches
            # before PATH, so name the ccache compilers explicitly.
            os.environ['CC'] = os.path.join(ccache_exe_dir, 'cc')
            os.environ['CXX'] = os.path.join(ccache_exe_dir, 'c++')
            # The Docker image is rebuilt from scratch on every job, so the
            # compiler binary's mtime changes even when its content (and the
            # apt package providing it) hasn't. ccache's default
            # compiler_check=mtime treats that as a different compiler and
            # discards the whole cache, turning any Docker layer-cache miss
            # into a full, uncached rebuild of every package in the job.
            os.environ['CCACHE_COMPILERCHECK'] = 'content'
            # Required for ccache to cache compilations that consume a
            # precompiled header (e.g. rviz_default_plugins/rviz_common);
            # without it every PCH-using translation unit is uncacheable
            # ("Could not use precompiled header"). See ccache(1),
            # PRECOMPILED HEADERS.
            os.environ['CCACHE_SLOPPINESS'] = 'pch_defines,time_macros'
            # Each job builds in its own Jenkins workspace. Hash paths relative
            # to it, so that jobs can use each other's cache entries, but keep
            # absolute paths in the compiler output for the warnings report.
            os.environ['CCACHE_BASEDIR'] = os.path.abspath(self.args.workspace)
            os.environ['CCACHE_NOHASHDIR'] = 'true'
            os.environ['CCACHE_ABSSTDERR'] = 'true'
            print('# BEGIN SUBSECTION: ccache stats (before)')
            self.run(['ccache', '-s'])
            self.ccache_stats_before = self._ccache_stats()
            print('# END SUBSECTION')
        else:
            warn('ccache does not appear to be installed; not modifying PATH')

    def post(self):
        if self.use_ccache:
            print('# BEGIN SUBSECTION: ccache stats (after)')
            self.run(['ccache', '-s'])
            self._print_ccache_build_stats()
            print('# END SUBSECTION')

    def _ccache_stats(self):
        output = subprocess.check_output(['ccache', '--print-stats'], text=True)
        return {key: int(value) for key, value in map(str.split, output.splitlines())}

    def _print_ccache_build_stats(self):
        # 'ccache -s' prints totals since the agent's cache was created, so
        # print what this build added to them, on one line that is easy to parse.
        after = self._ccache_stats()

        def added(key):
            return after.get(key, 0) - self.ccache_stats_before.get(key, 0)

        hits = added('direct_cache_hit') + added('preprocessed_cache_hit')
        misses = added('cache_miss')
        hit_rate = 100 * hits / (hits + misses) if hits + misses else 0
        print('ccache build stats: hits={} misses={} hit_rate={:.1f}% cleanups={} size_gib={:.1f}'
              .format(hits, misses, hit_rate, added('cleanups_performed'),
                      after.get('cache_size_kibibyte', 0) / 2**20))

    def show_env(self):
        # Show the env
        self.run(['export'], shell=True)
        # Show what pip has
        self.run(['"%s"' % self.python, '-m', 'pip', 'list'], shell=True)

    def setup_env(self):
        current_run = self.run

        def with_vendors(cmd, **kwargs):
            # Ensure shell is on since we're using &&
            kwargs['shell'] = True
            # Pass along to the original runner
            return current_run(cmd, **kwargs)

        # Push the custom runner
        self.push_run(with_vendors)
