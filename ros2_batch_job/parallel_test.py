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

"""
Run 'colcon test' for several packages at once, each in its own ROS domain.

Usage: parallel_test.py WORKERS COLCON [colcon test arguments...]
"""

import os
import queue
import socket
import subprocess
import sys
import threading
import time

# Slowest first, so that a long package doesn't start last. Others run in batches.
SLOW_PACKAGES = [
    'test_communication',
    'rcl',
    'rclcpp',
    'rosbag2_transport',
    'rclpy',
    'ros2param',
    'test_rmw_implementation',
    'test_launch_ros',
    'ros2topic',
    'test_rclcpp',
    'demo_nodes_cpp',
    'sros2',
    'rosidl_generator_tests',
    'test_security',
    'ros2log',
    'rosbag2_tests',
    'rcl_action',
    'test_quality_of_service',
    'rosidl_generator_py',
    'ros2action',
    'fastcdr',
    'ros2lifecycle',
    'launch_testing',
]
# These share the LTTng session daemon, so they can't overlap.
TRACING_PACKAGES = [
    'lttngpy',
    'ros2trace',
    'test_ros2trace',
    'test_tracetools',
    'test_tracetools_launch',
    'tracetools',
    'tracetools_launch',
    'tracetools_read',
    'tracetools_test',
    'tracetools_trace',
]
BATCH_SIZE = 8

# From domain_coordinator, which gives isolated tests IDs from 1 to 100, lowest first.
DOMAIN_PORT_BASE = 32768
MAX_DOMAIN_ID = 100


def split_selection_args(args):
    """Separate the '--packages-*' options and their values from the other arguments."""
    selection, other = [], []
    target = other
    for arg in args:
        if arg.startswith('-'):
            target = selection if arg.startswith('--packages-') else other
        target.append(arg)
    return selection, other


def make_batches(packages):
    remaining = set(packages)
    batches = [[name] for name in SLOW_PACKAGES if name in remaining]
    tracing = [name for name in TRACING_PACKAGES if name in remaining]
    if tracing:
        batches.append(tracing)
    remaining -= {name for batch in batches for name in batch}
    rest = [name for name in packages if name in remaining]
    batches += [rest[i:i + BATCH_SIZE] for i in range(0, len(rest), BATCH_SIZE)]
    return batches


def reserve_domains(count):
    """Reserve domain IDs in the way that domain_coordinator does."""
    reserved = []
    for domain_id in range(MAX_DOMAIN_ID, 0, -1):
        if len(reserved) == count:
            break
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(('', DOMAIN_PORT_BASE + domain_id))
        except OSError:
            sock.close()
            continue
        reserved.append((domain_id, sock))
    if len(reserved) < count:
        raise RuntimeError('Failed to reserve {} ROS domain IDs'.format(count))
    return reserved


def list_packages(colcon, base_args, selection):
    output = subprocess.check_output(
        [colcon, 'list', '--names-only', '--topological-order'] + base_args + selection,
        stdin=subprocess.DEVNULL, universal_newlines=True)
    return output.split()


def main(argv):
    workers, colcon, args = int(argv[0]), argv[1], argv[2:]
    selection, test_args = split_selection_args(args)
    base_args = []
    if '--base-paths' in test_args:
        index = test_args.index('--base-paths')
        base_args = test_args[index:index + 2]

    packages = list_packages(colcon, base_args, selection)
    batches = queue.Queue()
    for batch in make_batches(packages):
        batches.put(batch)
    print('Testing {} packages with {} workers'.format(len(packages), workers), flush=True)

    print_lock = threading.Lock()
    return_codes = []

    def work(domain_id):
        env = dict(os.environ, ROS_DOMAIN_ID=str(domain_id))
        while True:
            try:
                batch = batches.get_nowait()
            except queue.Empty:
                return
            # Separate log directories, because colcon names them by the second.
            cmd = [colcon, '--log-base', os.path.join('log', 'test_domain_%d' % domain_id), 'test']
            cmd += ['--packages-select'] + batch + test_args
            start = time.monotonic()
            result = subprocess.run(
                cmd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            return_codes.append(result.returncode)
            with print_lock:
                sys.stdout.buffer.write(result.stdout)
                print('==> ROS_DOMAIN_ID={}, {:.0f} s, returned {}: {}'.format(
                    domain_id, time.monotonic() - start, result.returncode, ' '.join(batch)))
                sys.stdout.flush()

    start = time.monotonic()
    expected = batches.qsize()
    reserved = reserve_domains(workers)
    threads = [threading.Thread(target=work, args=(domain_id,)) for domain_id, _ in reserved]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for _, sock in reserved:
        sock.close()

    print('Tested {} packages in {:.0f} s'.format(len(packages), time.monotonic() - start))
    if len(return_codes) != expected:
        print('Some packages were not tested', file=sys.stderr)
        return 1
    return next((code for code in return_codes if code), 0)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
