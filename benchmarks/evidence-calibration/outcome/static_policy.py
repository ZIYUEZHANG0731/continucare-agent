class Static:
    def observe(self, scope, source, usable):
        pass

    def choose(self, scope, eligible):
        return next(iter(eligible), None)


def new_policy():
    return Static()
