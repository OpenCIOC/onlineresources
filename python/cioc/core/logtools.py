# =========================================================================================
#  Copyright 2016 Community Information Online Consortium (CIOC) and KCL Software Solutions Inc.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
# =========================================================================================

import logging.handlers
import os
import stat
import time

from . import constants as const

_app_name = None
_log_root = None


def _get_app_name():
    global _app_name
    if _app_name is None:
        app_path = os.path.normpath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..")
        )
        _app_name = os.path.split(app_path)[1]

    return _app_name


class DatedLogHandler(logging.handlers.BaseRotatingHandler):
    interval = 60 * 60 * 24

    def __init__(self, name):
        global _log_root

        app_name = _get_app_name()

        if _log_root is None:
            _log_root = os.environ.get("CIOC_LOG_ROOT", "d:\\logs")

        self._logfilename = os.path.join(_log_root, app_name, "python", name)
        self._logfiletemplate = self._logfilename.replace("%", "%%") + ".%Y-%m-%d"

        current_time = int(time.time())
        current_filename = self._get_filename(current_time)

        if os.path.exists(self._logfilename):
            t = int(os.stat(self._logfilename)[stat.ST_MTIME])
            target_filename = self._get_filename(t)
            if not os.path.exists(target_filename):
                self.rotate(self._logfilename, target_filename)

        self.rolloverAt = self.computeRollover(current_time)

        logging.handlers.BaseRotatingHandler.__init__(
            self, current_filename, mode="a", encoding="utf-8", delay=False
        )

    def _get_filename(self, current_time: int):
        return time.strftime(self._logfiletemplate, time.gmtime(current_time))

    def computeRollover(self, currentTime: int):
        t = time.gmtime(currentTime)
        currentHour = t[3]
        currentMinute = t[4]
        currentSecond = t[5]

        rotate_ts = self.interval
        r = rotate_ts - ((currentHour * 60 + currentMinute) * 60 + currentSecond)
        if r <= 0:
            r += self.interval

        return currentTime + r

    def shouldRollover(self, record):
        t = int(time.time())
        return t >= self.rolloverAt

    def doRollover(self):
        currentTime = int(time.time())

        self.close()

        self.baseFilename = self._get_filename(currentTime)
        self.stream = self._open()

        self.rolloverAt = self.computeRollover(currentTime)


class TimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """
    A version of logging.handlers.TimedRotatingFileHandler that knows about the
    location to store log files and calculates the path based on the app name. It also
    always stores to a dated filename.
    """

    def __init__(self, name):
        global _log_root

        app_name = _get_app_name()

        if _log_root is None:
            _log_root = os.environ.get("CIOC_LOG_ROOT", "d:\\logs")

        self._logfilename = os.path.join(_log_root, app_name, "python", name)

        logging.handlers.TimedRotatingFileHandler.__init__(
            self, self._logfilename, "midnight", delay=False
        )

        t = self.rolloverAt - self.interval
        if self.utc:
            timeTuple = time.gmtime(t)
        else:
            timeTuple = time.localtime(t)

        self.baseFilename = os.path.abspath(
            self._logfilename + "." + time.strftime(self.suffix, timeTuple)
        )

    def doRollover(self):
        """
        do a rollover; in this case, a date/time stamp is appended to the filename
        when the rollover happens.  However, you want the file to be named for the
        start of the interval, not the current time.  If there is a backup count,
        then we have to get a list of matching filenames, sort them and remove
        the one with the oldest suffix.
        """
        t = self.rolloverAt - self.interval
        if self.utc:
            timeTuple = time.gmtime(t)
        else:
            timeTuple = time.localtime(t)

        self.baseFilename = os.path.abspath(
            self._logfilename + "." + time.strftime(self.suffix, timeTuple)
        )

        if self.stream:
            self.stream.close()
            self.stream = None

        self.mode = "w"
        self.stream = self._open()
        currentTime = int(time.time())
        newRolloverAt = self.computeRollover(currentTime)
        while newRolloverAt <= currentTime:
            newRolloverAt = newRolloverAt + self.interval
        # If DST changes and midnight or weekly rollover, adjust for this.
        if (self.when == "MIDNIGHT" or self.when.startswith("W")) and not self.utc:
            dstNow = time.localtime(currentTime)[-1]
            dstAtRollover = time.localtime(newRolloverAt)[-1]
            if dstNow != dstAtRollover:
                if (
                    not dstNow
                ):  # DST kicks in before next rollover, so we need to deduct an hour
                    newRolloverAt = newRolloverAt - 3600
                else:  # DST bows out before next rollover, so we need to add an hour
                    newRolloverAt = newRolloverAt + 3600
        self.rolloverAt = newRolloverAt


_server = None


class SMTPHandler(logging.handlers.SMTPHandler):
    def __init__(self, subject, credentials=None, secure=None):
        global _server
        if _server is None:
            _server = os.environ.get("CIOC_MAILHOST", "127.0.0.1")
        server = _server

        app_name = _get_app_name()

        subject = subject.format(site_name=app_name)

        super().__init__(
            server,
            const.CIOC_TASK_NOTIFY_EMAIL,
            [const.CIOC_TASK_NOTIFY_EMAIL],
            subject,
            credentials,
            secure,
        )
