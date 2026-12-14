from contextvars import ContextVar, copy_context

_authentication_token = ContextVar("ch_authentication_token", default=None)


def set_authentication_token(authentication_token):
    # Set even when there is none: where a context outlives a request (a thread
    # serving one request after another), a request without a token would
    # otherwise run with the previous request's.
    _authentication_token.set(authentication_token or None)


def get_authentication_token():
    return _authentication_token.get()
