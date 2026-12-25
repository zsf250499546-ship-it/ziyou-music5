class ProxiedSessionClient:
    def __init__(self, *args, **kwargs):
        pass

    def getrandomproxy(self, *args, **kwargs):
        return None


class ProxiflyProxiedSession(ProxiedSessionClient):
    pass


class freeproxy:
    ProxiedSessionClient = ProxiedSessionClient
    ProxiflyProxiedSession = ProxiflyProxiedSession
