"""Trusted external-signal bridge; program-generated signals are checked at senders."""
class ExternalShutdown(KeyboardInterrupt):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def received_signal(signum):
    raise ExternalShutdown(signum)
