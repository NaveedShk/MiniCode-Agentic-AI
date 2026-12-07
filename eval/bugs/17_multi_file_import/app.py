from helpers import normalise


def process(names):
    return [normalise(n) for n in names]
