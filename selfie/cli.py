#!/usr/bin/env python

import os
import re
import sys
import time
import json
import errno
import fcntl
import shlex
import socket
import hashlib
import logging
import platform
import getpass as gp
import datetime as dt
import argparse as ap
import subprocess as sp
from selfie import getenv

logger = logging.getLogger(__name__)

# freedesktop.org os-release, present on essentially every systemd-era distro
OS_RELEASE_FILES = (
    '/etc/os-release',
    '/usr/lib/os-release'
)

# single-line release files used by distros that predate os-release
LEGACY_RELEASE_FILES = (
    '/etc/system-release',
    '/etc/redhat-release',
    '/etc/centos-release',
    '/etc/SuSE-release',
    '/etc/gentoo-release',
    '/etc/alpine-release'
)

def main():
    parser = ap.ArgumentParser()
    parser.add_argument('-o', '--output-file', type=os.path.expanduser,
        help='Output provenance file')
    parser.add_argument('-l', '--lock', action='store_true',
        help='Lock the provenance file for duration of subprocess')
    parser.add_argument('-m', '--mask',
        help='Comma separated list of environment variables to mask out')
    parser.add_argument('-p', '--polling-interval', default=0.5,
        help='How frequently to check for process termination, in seconds')
    parser.add_argument('-e', '--include-env', action='store_true',
        help='Include environment variables in output file')
    parser.add_argument('command', nargs=ap.REMAINDER)
    parser.add_argument('-v', '--verbose', action='store_true',
        help='Increase verbosity')
    args = parser.parse_args()

    level = logging.INFO
    if args.verbose:
        level = logging.DEBUG
    logging.basicConfig(level=level)

    if not args.command:
        logger.critical('no command specified')
        parser.print_usage()
        sys.exit(1)

    if args.mask:
        args.mask = args.mask.split(',')
    else:
        args.mask = list()
    exe = which(args.command[0])
    if exe is None:
        exe = os.path.realpath(args.command[0])
    cwd = os.getcwd()
    start = time.time()
    # run process
    proc = sp.Popen(args.command)
    # create provenance blob
    P = {
        'basename': os.path.basename(exe),
        'dirname': os.path.dirname(exe),
        'sha512': sha512file(exe),
        'bytes': os.path.getsize(exe),
        'command': args.command,
        'command_str': sp.list2cmdline(args.command),
        'pid': proc.pid,
        'returncode': proc.returncode,
        'start': start,
        'start_date': dt.datetime.fromtimestamp(start).strftime('%Y-%m-%d'),
        'start_time': dt.datetime.fromtimestamp(start).strftime('%H:%M:%S'),
        'end': None,
        'end_date': None,
        'end_time': None,
        'username': gp.getuser(),
        'mtime': dt.datetime.fromtimestamp(os.path.getmtime(exe)).isoformat(),
        'cwd': cwd,
        'os': getos(),
        'cpu': getcpu(),
        'hostname': socket.gethostname(),
        'dist': getdistro(),
        'elapsed': None
    }
    # add environment variables
    if args.include_env:
        P['env'] = getenv(mask=args.mask)
    # write the provenance file and lock it
    if args.output_file:
        fd = os.open(args.output_file, os.O_RDWR|os.O_CREAT)
        fo = os.fdopen(fd, 'w')
        if args.lock:
            try:
                logger.debug('locking %s', args.output_file)
                fcntl.lockf(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            except IOError as e:
                if e.errno == errno.EWOULDBLOCK:
                    logger.critical('another process has locked {0}'.format(args.output_file))
                    sys.exit(2)
                raise e
        logger.debug('writing provenance to %s', args.output_file)
        fo.write(json.dumps(P, indent=2))
        fo.flush()
        os.fsync(fd)
    # wait for process to finish
    while True:
        proc.poll()
        if proc.returncode is not None:
            break
        time.sleep(args.polling_interval)
    end = time.time()
    # update provenance file
    P.update({
        'returncode': proc.returncode,
        'end': end,
        'end_date': dt.datetime.fromtimestamp(end).strftime('%Y-%m-%d'),
        'end_time': dt.datetime.fromtimestamp(end).strftime('%H:%M:%S'),
        'elapsed': end-start
    })
    if not args.output_file:
        print(json.dumps(P, indent=2))
    else:
        fo.seek(0)
        fo.write(json.dumps(P, indent=2))
        fo.flush()
        os.fsync(fd)
        fo.close()
    # exit with returncode of subprocess
    sys.exit(int(proc.returncode))

def getdistro():
    '''
    Return a human readable description of the operating system
    distribution, or None if one cannot be determined.

    Sources are tried in descending order of reliability: the
    freedesktop.org os-release file, the lsb_release command, the
    older single-line /etc/*-release files, and finally macOS
    sw_vers.
    '''
    info = osrelease()
    if info.get('PRETTY_NAME'):
        return info['PRETTY_NAME']
    if info.get('NAME'):
        if info.get('VERSION'):
            return '{0} {1}'.format(info['NAME'], info['VERSION'])
        return info['NAME']
    # lsb_release is a separate, frequently absent package
    output = checkoutput(['lsb_release', '-d', '-s'])
    if output:
        return output.strip('"')
    for f in LEGACY_RELEASE_FILES:
        try:
            with open(f) as fo:
                line = fo.readline().strip()
        except OSError as e:
            logger.debug('could not read %s: %s', f, e)
            continue
        if line:
            return line
    output = macos()
    if output:
        return output
    logger.debug('could not determine operating system distribution')
    return None

def osrelease():
    '''
    Return the contents of the freedesktop.org os-release file as a
    dictionary, or an empty dictionary if the file does not exist.
    '''
    # Python 3.10 and later ship a parser for this format
    reader = getattr(platform, 'freedesktop_os_release', None)
    if reader:
        try:
            return reader()
        except OSError as e:
            logger.debug('could not read os-release: %s', e)
            return dict()
    for f in OS_RELEASE_FILES:
        try:
            with open(f) as fo:
                content = fo.read()
        except OSError as e:
            logger.debug('could not read %s: %s', f, e)
            continue
        return parseosrelease(content)
    return dict()

def parseosrelease(content):
    '''
    Parse the shell-like KEY=VALUE syntax of an os-release file.
    '''
    info = dict()
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k,v = line.split('=', 1)
        try:
            v = ' '.join(shlex.split(v))
        except ValueError:
            v = v.strip('\'"')
        info[k.strip()] = v
    return info

def macos():
    '''
    Return a description of the macOS release, or None.
    '''
    name = checkoutput(['sw_vers', '-productName'])
    version = checkoutput(['sw_vers', '-productVersion'])
    if name and version:
        return '{0} {1}'.format(name, version)
    if name:
        return name
    version = platform.mac_ver()[0]
    if version:
        return 'macOS {0}'.format(version)
    return None

def getos():
    output = sp.check_output(['uname', '-a']).strip()
    return output.decode()

def which(x):
    for p in os.environ.get('PATH').split(os.pathsep):
        p = os.path.join(p, x)
        if os.path.exists(p):
            return os.path.abspath(p)
    return None

def getcpu():
    '''
    Return information about the CPU as a dictionary, or an empty
    dictionary if nothing can be determined. Keys are passed through
    verbatim from whichever source answered, so they vary by platform.
    '''
    for source in (lscpu, proccpuinfo, sysctlcpu):
        info = source()
        if info:
            return info
    logger.debug('could not determine cpu information')
    return dict()

def lscpu():
    '''
    Parse the output of lscpu, part of util-linux.
    '''
    output = checkoutput(['lscpu'])
    if not output:
        return dict()
    return parsecolon(output)

def proccpuinfo():
    '''
    Parse the first stanza of /proc/cpuinfo, which describes a single
    logical processor. Used where lscpu is not installed.
    '''
    try:
        with open('/proc/cpuinfo') as fo:
            content = fo.read()
    except OSError as e:
        logger.debug('could not read /proc/cpuinfo: %s', e)
        return dict()
    # stanzas are separated by a blank line, one per logical processor
    stanza = content.split('\n\n', 1)[0]
    return parsecolon(stanza)

def sysctlcpu():
    '''
    Parse hardware entries out of sysctl, for macOS and the BSDs.
    '''
    output = checkoutput(['sysctl', '-a'])
    if not output:
        return dict()
    info = dict()
    for line in output.splitlines():
        if not line.startswith(('hw.', 'machdep.cpu.')):
            continue
        match = re.match(r'([^:=]+?)\s*[:=]\s*(.*)', line)
        if not match:
            continue
        k,v = match.groups()
        info[k] = v.strip()
    return info

def parsecolon(output):
    '''
    Parse "key: value" lines, skipping any line that does not match
    rather than raising.
    '''
    info = dict()
    for line in output.splitlines():
        match = re.match(r'(.*?):\s*(.*)', line)
        if not match:
            logger.debug('skipping unparseable line "%s"', line)
            continue
        k,v = match.groups()
        info[k.strip()] = v.strip()
    return info

def checkoutput(cmd):
    '''
    Run cmd and return its decoded standard output, or None if the
    command does not exist or exits non-zero.
    '''
    try:
        output = sp.check_output(cmd, stderr=sp.DEVNULL)
    except (OSError, sp.CalledProcessError) as e:
        logger.debug('command %s failed: %s', cmd, e)
        return None
    return output.decode('utf-8', 'replace').strip()

def sha512file(f):
    f = os.path.expanduser(f)
    with open(f, 'rb') as fo:
        return hashlib.sha512(fo.read()).hexdigest()

if __name__ == '__main__':
    main()
