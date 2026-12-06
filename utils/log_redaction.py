"""Keep bearer-style SMS Relay destination URLs out of application logs."""
import logging
import re


class SMSRelaySecretFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        record.msg = re.sub(r'(/payments/sms-relay/)[A-Za-z0-9_-]+', r'\1[REDACTED]', message)
        record.args = ()
        return True
