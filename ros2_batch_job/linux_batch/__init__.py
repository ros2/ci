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
            # The cache is shared by every job that runs on the agent, and one cold
            # build adds up to 2.4 GB. The default limit of 5 GB evicts entries
            # that the next jobs need.
            os.environ['CCACHE_MAXSIZE'] = '20G'
            print('# BEGIN SUBSECTION: ccache stats (before)')
            self.run(['ccache', '-s'])
            print('# END SUBSECTION')
        else:
            warn('ccache does not appear to be installed; not modifying PATH')

    def post(self):
        if self.use_ccache:
            print('# BEGIN SUBSECTION: ccache stats (after)')
            self.run(['ccache', '-s'])
            print('# END SUBSECTION')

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
