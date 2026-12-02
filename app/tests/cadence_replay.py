"""Lisp-form SKILL subset and deterministic Allegro mocks for package tests."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
import json
import math
import operator
import re


class ReplayError(Exception):
    """The source is outside the subset, or a SKILL error reached the caller."""


class _SkillError(ReplayError):
    """Errors raised by SKILL or an AXL call, which errset can catch."""


class Symbol(str):
    pass


class Keyword(str):
    pass


_TOKEN = re.compile(r'''\s+|;[^\n]*|"(?:[^"\\\r\n]|\\["\\n])*"|[()']|[^\s();'"]+''')
_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)')
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')


def _tokens(source):
    if isinstance(source, bytes):
        try:
            source = source.decode('ascii')
        except UnicodeDecodeError as exc:
            raise ReplayError('SKILL source must be ASCII') from exc
    if not source.isascii():
        raise ReplayError('SKILL source must be ASCII')
    pos = 0
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        if match is None:
            raise ReplayError(f'Invalid token at character {pos}')
        token, pos = match[0], match.end()
        if token.isspace() or token.startswith(';'):
            continue
        if token in ("'", '(', ')'):
            yield _DELIMITERS[token]
        elif token.startswith('"'):
            yield json.loads(token)
        elif _NUMBER.fullmatch(token):
            yield Decimal(token) if '.' in token else int(token)
        elif token.startswith('?') and _IDENTIFIER.fullmatch(token[1:]):
            yield Keyword(token[1:])
        elif _IDENTIFIER.fullmatch(token) and source[pos:pos+1] != '(':
            yield Symbol(token)
        else:
            raise ReplayError(f'Invalid Lisp-form token: {token!r}')


def read(source):
    """Read ASCII source into forms. Quote expands to an explicit quote form."""
    # Wrap structural tokens separately from strings containing the same character.
    tokens = _tokens(source)
    end = object()

    def expression(token):
        if token is _QUOTE:
            return [Symbol('quote'), expression(next(tokens, end))]
        if token is _OPEN:
            children = []
            for child in tokens:
                if child is _CLOSE:
                    return children
                children.append(expression(child))
            raise ReplayError('Unclosed list')
        if token is _CLOSE or token is end:
            raise ReplayError('Unexpected end or closing parenthesis')
        return token

    return [expression(token) for token in tokens]


_QUOTE, _OPEN, _CLOSE = object(), object(), object()
_DELIMITERS = {"'": _QUOTE, '(': _OPEN, ')': _CLOSE}


def _nil(value):
    return value is None or isinstance(value, list) and not value


def _truth(value):
    return not _nil(value)


def _list(value):
    if _nil(value):
        return []
    if not isinstance(value, list):
        raise _SkillError('Expected a proper list')
    return value


def _nth(index, value):
    items = _list(value)
    return items[index] if 0 <= index < len(items) else None


def _equal(a, b):
    if _nil(a) or _nil(b):
        return _nil(a) and _nil(b)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, str) or isinstance(b, str):
        return type(a) is type(b) and a == b
    return a == b


def _eq(a, b):
    return a is b or (_nil(a) and _nil(b)) or type(a) is type(b) in (int, Symbol) and a == b


def _assoc(key, rows):
    return next((row for row in _list(rows) if _equal(key, _nth(0, row))), None)


def _append(*lists):
    return [value for part in lists for value in _list(part)]


def _nconc(*lists):
    nonempty = [part for part in lists if _list(part)]
    if not nonempty:
        return None
    for left, right in reversed(list(zip(nonempty, nonempty[1:]))):
        left.extend(right)
    return nonempty[0]


def _skill_repr(value):
    if _nil(value):
        return 'nil'
    if value is True:
        return 't'
    if type(value) is str:
        return json.dumps(value)
    if isinstance(value, list):
        return '(' + ' '.join(map(_skill_repr, value)) + ')'
    return str(value)


def _format(template, *values):
    args = iter(values)

    def substitute(match):
        code = match[0]
        if code == '%%':
            return '%'
        value = next(args, _OPEN)
        if value is _OPEN:
            raise _SkillError('Missing printf argument')
        return _skill_repr(value) if code == '%L' else code % value

    result = re.sub(r'%[%Lsdfg]', substitute, template)
    if next(args, _OPEN) is not _OPEN:
        raise _SkillError('Extra printf argument')
    return result


def _error(template, *values):
    raise _SkillError(_format(template, *values).rstrip())


def _numberp(value):
    return type(value) in (int, Decimal)


_BUILTINS = {
    'car': lambda v: _nth(0, v), 'cadr': lambda v: _nth(1, v), 'caddr': lambda v: _nth(2, v),
    'cdr': lambda v: _list(v)[1:] or None, 'nth': _nth,
    'list': lambda *v: list(v), 'cons': lambda v, tail: [v, *_list(tail)],
    'append': _append, 'nconc': _nconc, 'length': lambda v: len(_list(v)),
    'reverse': lambda v: list(reversed(_list(v))), 'assoc': _assoc,
    'null': _nil, 'equal': _equal, 'eq': _eq, 'zerop': lambda v: v == 0,
    'plus': lambda *v: sum(v), 'minus': operator.neg, 'times': lambda *v: math.prod(v),
    'quotient': operator.truediv, 'difference': operator.sub, 'lessp': operator.lt,
    'greaterp': operator.gt, 'strcat': lambda *v: ''.join(v),
    'concat': lambda *v: Symbol(''.join(v)), 'sprintf': lambda port, fmt, *v: _format(fmt, *v),
    'error': _error, 'symbolp': lambda v: isinstance(v, Symbol) or _nil(v) or v is True,
    'stringp': lambda v: type(v) is str, 'numberp': _numberp,
}
_SPECIAL = {'quote', 'procedure', 'let', 'setq', 'foreach', 'if',
            'when', 'unless', 'cond', 'and', 'or', 'errset'}


def _quote(node):
    if isinstance(node, Symbol) and node in ('t', 'nil'):
        return True if node == 't' else None
    if isinstance(node, list):
        return [_quote(child) for child in node] or None
    return node


class _Scope:
    def __init__(self, parent=None, values=None):
        self.parent = parent
        self.values = dict(values or ())

    def owner(self, name):
        if name in self.values or self.parent is None:
            return self
        return self.parent.owner(name)

    def get(self, name):
        try:
            return self.owner(name).values[name]
        except KeyError as exc:
            raise ReplayError(f'Unbound symbol: {name}') from exc

    def set(self, name, value):
        if not isinstance(name, Symbol) or name in ('t', 'nil'):
            raise ReplayError('Expected a writable symbol')
        self.owner(name).values[name] = value
        return value


@dataclass
class Replay:
    calls: list = field(default_factory=list)
    pins: list = field(default_factory=list)  # (number, stack, x, y, rotation)
    padstacks: dict = field(default_factory=dict)
    padstacks_on_disk: set = field(default_factory=set)
    shapes: dict = field(default_factory=lambda: defaultdict(list))
    paths: list = field(default_factory=list)
    texts: list = field(default_factory=list)
    props: dict = field(default_factory=dict)
    step_call: tuple | None = None
    step_mapping: dict | None = None
    units: list | None = None
    extents: list | None = None
    saved: bool = False
    compiled: bool = False
    log_lines: list = field(default_factory=list)


class Interpreter:
    def __init__(self, *, fail_step=False, fail_compile=False):
        self.result = Replay()
        self.fail_step = fail_step
        self.fail_compile = fail_compile
        self.scope = _Scope(values={Symbol('t'): True, Symbol('nil'): None})
        self.procedures = {}
        self.builtins = dict(_BUILTINS, printf=self._printf, apply=self._apply, funcall=self._call)
        self.axl = {
            name: getattr(self, '_' + name) for name in (
                'axlDBChangeDesignUnits', 'axlDBGetDesignUnits', 'axlDBChangeDesignExtents',
                'make_axlPadStackPad', 'make_axlPadStackDrill', 'axlDBCreatePadStack',
                'axlPadstackToDisk', 'make_axlTextOrientation', 'make_axlPinText', 'axlDBCreatePin',
                'axlPathStart', 'axlPathLine', 'axlDBCreateShape', 'axlDBCreatePath',
                'axlDBAddProp', 'axlDBCreateText', 'axlStepSet', 'axlSaveDesign', 'axlCompileSymbol')
        }

    def run(self, source):
        try:
            return self._body(read(source), self.scope)
        except (ValueError, TypeError, IndexError, ArithmeticError) as exc:
            raise ReplayError(f'Invalid SKILL form: {exc}') from exc

    def _body(self, expressions, scope):
        result = None
        for expr in expressions:
            result = self._eval(expr, scope)
        return result

    def _eval(self, expr, scope):
        if isinstance(expr, Symbol):
            return scope.get(expr)
        if isinstance(expr, Keyword):
            raise ReplayError(f'Unexpected keyword: ?{expr}')
        if not isinstance(expr, list):
            return expr
        if not expr:
            return None
        name, *args = expr
        if not isinstance(name, Symbol):
            raise ReplayError(f'Invalid function position: {name!r}')
        if name in _SPECIAL:
            return self._special(name, args, scope)
        positional, keywords = [], {}
        args = iter(args)
        for arg in args:
            if isinstance(arg, Keyword):
                if arg in keywords:
                    raise ReplayError(f'Duplicate keyword: ?{arg}')
                keywords[str(arg)] = self._eval(next(args, _OPEN), scope)
                if keywords[str(arg)] is _OPEN:
                    raise ReplayError(f'Missing value for ?{arg}')
            elif keywords:
                raise ReplayError('Positional argument after keyword arguments')
            else:
                positional.append(self._eval(arg, scope))
        return self._call(name, *positional, **keywords)

    def _special(self, name, args, scope):
        evaluate = lambda node: self._eval(node, scope)
        if name == 'quote':
            node, = args
            return _quote(node)
        if name == 'procedure':
            signature, *body = args
            proc, *params = signature
            if not isinstance(proc, Symbol) or any(not isinstance(p, Symbol) for p in params):
                raise ReplayError('Invalid procedure signature')
            self.procedures[proc] = (params, body, scope)
            return proc
        if name == 'let':
            bindings, *body = args
            values = {}
            for binding in bindings:
                if isinstance(binding, Symbol):
                    values[binding] = None
                else:
                    variable, init = binding
                    values[variable] = evaluate(init)
            return self._body(body, _Scope(scope, values))
        if name == 'setq':
            variable, value = args
            return scope.set(variable, evaluate(value))
        if name == 'foreach':
            variable, items, *body = args
            local = _Scope(scope, {variable: None})
            for item in _list(evaluate(items)):
                local.set(variable, item)
                self._body(body, local)
            return None
        if name == 'if':
            condition, yes, no = args
            return evaluate(yes if _truth(evaluate(condition)) else no)
        if name in ('when', 'unless'):
            condition, *body = args
            return self._body(body, scope) if _truth(evaluate(condition)) == (name == 'when') else None
        if name == 'cond':
            for condition, *body in args:
                value = evaluate(condition)
                if _truth(value):
                    return self._body(body, scope) if body else value
            return None
        if name in ('and', 'or'):
            value = True if name == 'and' else None
            for expr in args:
                value = evaluate(expr)
                if _truth(value) == (name == 'or'):
                    break
            return value
        if name == 'errset':
            expr, *print_flag = args
            if len(print_flag) > 1:
                raise ReplayError('errset takes at most one print flag')
            try:
                return [evaluate(expr)]
            except _SkillError as exc:
                if print_flag and _truth(evaluate(print_flag[0])):
                    self.result.log_lines.append(str(exc))
                return None
        raise ReplayError(f'Unknown special form: {name}')

    def _apply(self, name, args):
        return self._call(name, *_list(args))

    def _call(self, name, *args, **kwargs):
        if not isinstance(name, Symbol):
            raise ReplayError(f'Expected a function symbol: {name!r}')
        if name in self.builtins or name in self.axl:
            function = self.builtins.get(name)
            if name in self.axl:
                self.result.calls.append((str(name), deepcopy(args), deepcopy(kwargs)))
                function = self.axl[name]
            try:
                result = function(*args, **kwargs)
            except (ArithmeticError, TypeError, ValueError) as exc:
                raise _SkillError(f'{name}: {exc}') from exc
            return None if result is False else result
        if name not in self.procedures:
            raise ReplayError(f'Unknown function: {name}')
        params, body, defining_scope = self.procedures[name]
        if kwargs or len(params) != len(args):
            raise ReplayError(f'Invalid call to {name}')
        return self._body(body, _Scope(defining_scope, zip(params, args)))

    def _printf(self, template, *values):
        text = _format(template, *values)
        self.result.log_lines.extend(text.splitlines())
        return len(text)

    def _dbid(self, kind, **data):
        return {'dbid': len(self.result.calls), 'kind': kind, **data}

    def _axlDBChangeDesignUnits(self, units, accuracy):
        self.result.units = [units, accuracy]
        return True

    def _axlDBGetDesignUnits(self):
        return self.result.units

    def _axlDBChangeDesignExtents(self, box):
        self.result.extents = box
        return True

    def _make_axlPadStackPad(self, *, layer, type, figure, figureSize, offset):
        if layer == 'DEFAULT_INTERNAL':
            raise _SkillError('The AXL layer name is DEFAULT INTERNAL')
        return self._dbid('pad', layer=layer, type=type, figure=figure, size=figureSize, offset=offset)

    def _make_axlPadStackDrill(self, *, holeType, plating, drillDiameter=None, slotSize=None):
        return self._dbid('drill', hole_type=holeType, plating=plating, diameter=drillDiameter,
                          slot_size=slotSize)

    def _axlDBCreatePadStack(self, name, drill, pads, overwrite):
        layers = {pad['layer'].replace(' ', '_'): pad for pad in _list(pads)}
        stack = self._dbid('padstack', name=name, drill=drill, layers=layers)
        self.result.padstacks[name] = stack
        return stack

    def _axlPadstackToDisk(self, name, filename):
        if name not in self.result.padstacks:
            raise _SkillError(f'Unknown padstack: {name}')
        if filename != name:
            raise _SkillError('Unexpected padstack output filename')
        self.result.padstacks_on_disk.add(name)
        return True

    def _make_axlTextOrientation(self, *, textBlock, justify, rotation=0, mirrored=None):
        return self._dbid('textOrientation', block=textBlock, rotation=rotation,
                          mirrored=_truth(mirrored), justify=justify)

    def _make_axlPinText(self, *, number, offset, text):
        return self._dbid('pinText', number=number, offset=offset, text=text)

    def _axlDBCreatePin(self, stack, point, pin_text, rotation):
        if stack not in self.result.padstacks:
            raise _SkillError(f'Unknown padstack: {stack}')
        number = pin_text['number'] if pin_text else None
        if number is not None and any(pin[0] == number for pin in self.result.pins):
            raise _SkillError(f'Duplicate pin: {number}')
        self.result.pins.append((number, stack, *point, rotation))
        return self._dbid('pin')

    def _axlPathStart(self, points, width):
        return self._dbid('constructionPath', points=list(points), width=width)

    def _axlPathLine(self, path, width, point):
        path['points'].append(point)
        return path

    def _axlDBCreateShape(self, path, filled, layer):
        points = path['points']
        if len(points) < 4 or points[0] != points[-1]:
            raise _SkillError('A shape needs a closed contour')
        shape = self._dbid('shape', layer=layer, filled=_truth(filled), points=points)
        self.result.shapes[layer].append(shape)
        return [shape, None]

    def _axlDBCreatePath(self, path, layer):
        line = self._dbid('path', layer=layer, points=path['points'], width=path['width'])
        self.result.paths.append(line)
        return [line, None]

    def _axlDBCreateText(self, text, point, orientation, layer, parent):
        obj = self._dbid('text', text=text, point=point, orientation=orientation, layer=layer)
        self.result.texts.append(obj)
        return [[obj], None]

    def _axlDBAddProp(self, objects, prop):
        name, text = prop
        value, units = text.split()
        if units != 'MM':
            raise _SkillError('Expected explicit millimeters for height')
        for obj in _list(objects):
            self.result.props.setdefault(obj['dbid'], {})[name] = Decimal(value)
        return [objects, None]

    def _axlStepSet(self, kind, symbol, filename, props):
        self.result.step_call = (kind, symbol, filename, props)
        if self.fail_step:
            raise _SkillError('Simulated axlStepSet failure')
        self.result.step_mapping = dict(zip(props[::2], props[1::2]))
        return True

    def _axlSaveDesign(self, *, mode, noConfirm, writeModel):
        self.result.saved = True
        return True

    def _axlCompileSymbol(self, *, symbol, silent, silentOnOverwrite):
        if self.fail_compile:
            return None
        if not self.result.saved:
            raise _SkillError('Compile requires a saved design')
        self.result.compiled = True
        return True


def replay(runtime, data, **options):
    interpreter = Interpreter(**options)
    interpreter.run(runtime)
    interpreter.run(data)
    return interpreter.result
