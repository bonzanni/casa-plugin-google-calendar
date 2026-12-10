import functools

import anyio


def run(fn, /, **kwargs):
    return anyio.run(functools.partial(fn, **kwargs))
