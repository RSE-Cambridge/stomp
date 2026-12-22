'''This module provides a class to translate Fortran to C++ (or CUDA or HIP).
Given a list of Fortran statements it replaces them with a call to a C++
function and generates a C++ source file containing the definition of that
function.'''

from enum import Enum, auto
import re
import textwrap

from fparser.two.Fortran2003 import Stop_Stmt
from psyclone.psyir.nodes import (
  Assignment,
  BinaryOperation,
  Call,
  CodeBlock,
  DataNode,
  Fparser2CodeBlock,
  IfBlock,
  IntrinsicCall,
  Literal,
  Loop,
  Reference,
  Routine,
  Schedule,
  Statement,
  StructureReference,
  UnaryOperation,
  WhileLoop,
)
from psyclone.psyir.symbols import (
  ArrayType,
  ContainerSymbol,
  DataSymbol,
  ImportInterface,
  RoutineSymbol,
  ScalarType,
  UnsupportedFortranType,
)

from stomp.message import StompMessage, StompMessageCode
from stomp.misc import if_else_chain

# Translation options
# -------------------


class TargetLang(Enum):
  '''Target language variant for C++ translator.'''
  CXX  = auto()
  HIP  = auto()
  CUDA = auto()


class FortranToCxxOptions:
  def __init__(self,
               # Name of C++ file to generate
               cxx_file_name: str,
               # Name of C++ function to generate
               cxx_func_name: str,
               # Default number of bytes in an integer (and a logical)
               bytes_in_integer: int,
               # Default number of bytes in a real
               bytes_in_real: int,
               # Target language variant
               target_lang: TargetLang):
    '''Construct options for the FortranToCxx translation class.

    :param cxx_file_name: Name of C++ file to generate.
    :param cxx_func_name: Name of C++ function to generate.
    :param bytes_in_integer: Default number of bytes in an integer
      (and a logical).
    :param bytes_in_real: Default number of bytes in a real.
    :param target_lang: Target language variant.
    '''
    self.cxx_file_name = cxx_file_name
    self.cxx_func_name = cxx_func_name
    self.bytes_in_integer = bytes_in_integer
    self.bytes_in_real = bytes_in_real
    self.target_lang = target_lang


# Enviroments
# -----------


class EnvEntry:
  '''An entry in a environment dictionary. An environment dictionary holds
  information about all variables/expressions that are accessed by
  statements being translated to C++.'''

  def __init__(self,
               rank: int,
               intrinsic_type: ScalarType.Intrinsic,
               precision: ScalarType.Precision | DataNode | int,
               value: DataNode,
               pass_by_value: bool = False,
               read_only: bool = False):
    '''Construct options for the FortranToCxx translation class.

    :param rank: Rank of the variable. A rank of 0 denotes a scalar.
    :param intrisic_type: Intrinisic type of the variable.
    :param precision: Precision/kind associated with the intrinisic type.
    :param value: The Fortran value to be passed the C++ function.
    :param pass_by_value: Where to pass the Fortran argument by value or
      by reference (default).
    :param read_only: Whether or not the value is read-only in the
      C++ function.
    '''
    self.rank = rank
    self.intrinsic_type = intrinsic_type
    self.precision = precision
    self.value = value
    self.pass_by_value = pass_by_value
    self.read_only = read_only

  def get_cxx_type(self,
                   bytes_in_integer: int,
                   bytes_in_real: int) -> str:
    '''Determine the C++ type for this entry.'''
    # First, try to handle integers and logicals
    if self.intrinsic_type in [ScalarType.Intrinsic.INTEGER,
                               ScalarType.Intrinsic.BOOLEAN]:
      prec = self.precision
      if (
        isinstance(prec, ScalarType.Precision)
        and prec == ScalarType.Precision.UNDEFINED
      ):
        prec = bytes_in_integer
      return tr_int_kind(prec)
    # Second, try to handle reals
    elif self.intrinsic_type == ScalarType.Intrinsic.REAL:
      prec = self.precision
      if isinstance(prec, ScalarType.Precision):
        if (
          prec == ScalarType.Precision.UNDEFINED
          or prec == ScalarType.Precision.SINGLE
        ):
          prec = bytes_in_real
        elif (
          prec == ScalarType.Precision.DOUBLE
          and bytes_in_real == 4
        ):
          prec = 8
      return tr_real_kind(prec)
    # If we reach here then signal an error by returning None
    return None

  def get_fortran_type(self,
                       bytes_in_integer: int,
                       bytes_in_real: int) -> str:
    '''Return a Fortran type that matches the C++ type for this entry.'''
    cxx_type = self.get_cxx_type(bytes_in_integer, bytes_in_real)
    if self.intrinsic_type == ScalarType.Intrinsic.BOOLEAN:
      if   cxx_type == "int8_t":  return "logical(1)"
      elif cxx_type == "int16_t": return "logical(2)"
      elif cxx_type == "int32_t": return "logical(4)"
      elif cxx_type == "int64_t": return "logical(8)"
    else:
      if   cxx_type == "int8_t":  return "integer(c_int8_t)"
      elif cxx_type == "int16_t": return "integer(c_int16_t)"
      elif cxx_type == "int32_t": return "integer(c_int32_t)"
      elif cxx_type == "int64_t": return "integer(c_int64_t)"
      elif cxx_type == "float":   return "real(c_float)"
      elif cxx_type == "double":  return "real(c_double)"
    return None


# Translation exceptions
# ----------------------


class FortranToCxxError(Exception):
  def __init__(self, msg: StompMessage):
    self.msg = msg
    super().__init__(msg.render())


# Main translation class
# ----------------------


class FortranToCxx:
  # Options passed to constructor
  opts: FortranToCxxOptions

  # The environment dictionary holds information about all
  # variables/expressions that need to be passed from the Fortran code
  # to the C++ function when the C++ function is invoked. It is indexed
  # by the C++ name for the variable/expression.
  env: dict[str, EnvEntry]

  # The routine holding the statements being translated
  routine: Routine

  # Local variable declarations for the generated C++ function
  cxx_locals: dict[str, str]

  # Current indentation level for C++ code generation
  cxx_indent_level: int

  def __init__(self, opts: FortranToCxxOptions):
    self.opts = opts

  def translate(self, stmts: list[Statement]) -> str:
    # If there are no statements, return the empty string
    if not stmts: return ""

    # Get the routine holding the statements
    routine = stmts[0].ancestor(Routine)
    if not routine:
      raise FortranToCxxError(
              "Statements to translate must reside in a subroutine.")
    self.routine = routine

    # Add import of standard "iso_c_binding" module
    c_binding_container = ContainerSymbol("iso_c_binding",
                                          wildcard_import=True,
                                          is_intrinsic=True)
    routine.symbol_table.add(c_binding_container)

    # Helper function to create kind symbols from iso_c_binding
    def c_kind(kind_name: str):
      return Reference(
               DataSymbol(
                 kind_name,
                 ScalarType.integer_type(),
                 interface=ImportInterface(c_binding_container)))

    # These are the Fortran statements that will replace the translated
    # statements
    new_statements = []

    # Check assumption that that the default integer kind
    # used by Stomp matches that used by the Fortran compiler.
    if   self.opts.bytes_in_integer == 1: expected_kind = "c_int8_t"
    elif self.opts.bytes_in_integer == 2: expected_kind = "c_int16_t"
    elif self.opts.bytes_in_integer == 4: expected_kind = "c_int32_t"
    elif self.opts.bytes_in_integer == 8: expected_kind = "c_int64_t"
    else: raise FortranToCxxError(f"Invalid 'bytes_in_integer' value "
                                  f"of '{self.opts.bytes_in_integer}'.")
    new_statements.append(
      stop_if(
        not_equal(default_integer_kind(), c_kind(expected_kind)),
        f"The default integer kind used by your Fortran compiler does not "
        f"match '{expected_kind}', the default integer kind used by Stomp. "
        f"Please provide a consistent default integer kind to the two."))

    # Check assumption that that the default real kind
    # used by Stomp matches that used by the Fortran compiler.
    if   self.opts.bytes_in_real == 4: expected_kind = "c_float"
    elif self.opts.bytes_in_real == 8: expected_kind = "c_double"
    else: raise FortranToCxxError(StompMessage(
                  code = StompMessageCode.CxxTranslationError,
                  description = f"Invalid 'bytes_in_real' value "
                                f"of '{self.opts.bytes_in_real}'."))
    new_statements.append(
      stop_if(
        not_equal(default_real_kind(), c_kind(expected_kind)),
        f"The default real kind used by your Fortran compiler does not "
        f"match '{expected_kind}', the default real kind used by Stomp. "
        f"Please provide a consistent default real kind to the two."))

    # The variable environment holds information about variables accessed
    # by the statements being translated to C++.
    self.env = {}

    # C++ local variables
    self.cxx_locals = {}

    # Translate the statements, one by one
    self.cxx_indent_level = 2
    cxx_statements = []
    for stmt in stmts:
      cxx_statements.append(self.tr_stmt(stmt))

    # Construct a C++ function containing the C++ statements
    cxx_func_args = []
    for (cxx_name, entry) in self.env.items():
      cxx_type = entry.get_cxx_type(self.opts.bytes_in_integer,
                                    self.opts.bytes_in_real)
      if not entry.pass_by_value:
        cxx_name = "*" + cxx_name
      cxx_func_args.append(f"  {cxx_type} {cxx_name}")
    cxx_func = (
      'extern "C" void ' + self.opts.cxx_func_name + "(\n" +
      ",\n".join(cxx_func_args) +
      "\n) {\n" +
      "\n".join(list(self.cxx_locals.values()) +
                cxx_statements) +
      "\n}")

    # Write the C++ function to a file
    with open(self.opts.cxx_file_name, "w") as cxx_file:
      cxx_file.write("#include <cstdint>\n")
      cxx_file.write("using std::int8_t;\n")
      cxx_file.write("using std::int16_t;\n")
      cxx_file.write("using std::int32_t;\n")
      cxx_file.write("using std::int64_t;\n")
      cxx_file.write("#include <cmath>\n")
      cxx_file.write("using std::abs;\n")
      if self.opts.target_lang == TargetLang.CXX:
        cxx_file.write("#include <algorithm>\n")
        cxx_file.write("using std::min;\n")
        cxx_file.write("using std::max;\n")
      elif self.opts.target_lang == TargetLang.CUDA:
        cxx_file.write("#include <cuda/std/algorithm>\n")
        cxx_file.write("using cuda::std::min;\n")
        cxx_file.write("using cuda::std::max;\n")
      elif self.opts.target_lang == TargetLang.HIP:
        cxx_file.write("#include <hip/std/algorithm>\n")
        cxx_file.write("using hip::std::min;\n")
        cxx_file.write("using hip::std::max;\n")
      cxx_file.write("\n")
      cxx_file.write(cxx_func)

    # Create a Fortran interface to the C++ function, including names
    # and declarations for all the dummy arguments
    f_dummy_name_list = []
    f_dummy_decl_list = []
    for (cxx_name, entry) in self.env.items():
      f_dummy_name_list.append(cxx_name)
      dummy_decl = entry.get_fortran_type(self.opts.bytes_in_integer,
                                          self.opts.bytes_in_real)
      if entry.rank == 0:
        if entry.pass_by_value:
          dummy_decl += ", value :: "
        elif entry.read_only:
          dummy_decl += ", intent(in) :: "
        else:
          dummy_decl += ", intent(inout) :: "
        dummy_decl += cxx_name
      else:
        dummy_decl += f", dimension(*), intent(inout) :: {cxx_name}"
      f_dummy_decl_list.append(dummy_decl)
    f_dummy_names = ", &\n      ".join(f_dummy_name_list)
    f_dummy_decls = "\n    ".join(f_dummy_decl_list)

    # The Fortran interface code
    fortran_interface_code = (
      f"interface\n"
      f"  subroutine {self.opts.cxx_func_name}( &\n"
      f"      {f_dummy_names}) bind(C)\n"
      f"    import :: c_int8_t, c_int16_t, &\n"
      f"              c_int32_t, c_int64_t, &\n"
      f"              c_float, c_double\n"
      f"    {f_dummy_decls}\n"
      f"  end subroutine\n"
      f"end interface\n"
    )

    # Add Fortran interface declaration for C++ function
    cxx_func_sym = RoutineSymbol(
                     self.opts.cxx_func_name,
                     UnsupportedFortranType(fortran_interface_code))
    routine.symbol_table.add(cxx_func_sym)

    # Construct a call to the C++ function
    actual_args = [entry.value for (name, entry) in self.env.items()]
    call = Call.create(cxx_func_sym, actual_args)
    new_statements.append(call)

    # Replace translated statements with new statements
    pos = stmts[0].position
    parent = stmts[0].parent
    for stmt in stmts: stmt.detach()
    for stmt in reversed(new_statements):
      parent.addchild(stmt, index=pos)

  def indent(self, line: str):
    '''Indent the given line of code by the current indentation level.'''
    indent = self.cxx_indent_level * " "
    return f"{indent}{line}"

  def tr_reference(self, ref: Reference) -> str:
    '''Translate a Fortran reference to C++.

    References that involve structure accessors are allowed provided
    that the final accessor is intrinsic and all others are not arrays.
    For example "x%y%z" and "x%y%z(i)" are allowed if "z" has intrinsic
    type but "x%arr(i)%z" and "x%arr(i)%z(j)" are not.

    This method will extend the environment with knowledge of this reference,
    ensuring that it gets passed to the C++ function upon invocation.'''

    # TODO: As an optimisation, it may be worthwhile checking if
    # the reference is a compile time constant and, if so, returning
    # its value, eliminating the indirection.

    # Determine C++ names for this reference
    (sig, indices) = ref.get_signature_and_indices()
    f_name = str(sig).lower()
    cxx_name = f_name.replace("%", "_DOT_")

    # Add this reference to the environment if we haven't seen it before
    if cxx_name not in self.env:

      # Ensure that all indices except the final one are empty
      if any(inds for inds in indices[:-1]):
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = ref,
          routine_name = self.routine.name,
          description = "Reference involves an array of structures, "
                        "which is not currently supported by the C++ "
                        "backend."))

      # Determine the rank of the final accessor, taking into account
      # the datatype if necessary
      rank = 0
      if indices[-1]:
        rank = len(indices[-1])
      dt = ref.datatype

      # Only intrinsic types are handled
      if not isinstance(dt, ScalarType):
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = ref,
          routine_name = self.routine.name,
          description = f"Encountered unknown, unsupported, or derived type "
                        f"in C++ backend: '{dt}'."))

      # Ensure that an array reference contains indices
      if rank > 0 and not indices[-1]:
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = ref,
          routine_name = self.routine.name,
          description = "Encountered array reference without indices, "
                        "which is not supported in the C++ backend."))

      # Ensure that the indices are not ranges
      if rank > 0:
        for inds in indices:
          for ind in inds:
            if not isinstance(ind, DataNode):
              raise FortranToCxxError(StompMessage(
                code = StompMessageCode.CxxTranslationError,
                node = ref,
                routine_name = self.routine.name,
                description = "Encountered array slice, which is not "
                              "not supported in the C++ backend."))

      # Create reference to scalar/array to pass to C++ function
      if len(sig) == 1:
        arg = Reference(ref.symbol)
      else:
        arg = StructureReference.create(ref.symbol, list(sig)[1:])

      # Extend environment
      self.env[cxx_name] = EnvEntry(
                             rank=rank,
                             intrinsic_type=dt.intrinsic,
                             precision=dt.precision,
                             value=arg,
                             read_only=ref.symbol.is_constant)

    # There is definitely an environment entry for this reference now
    entry = self.env[cxx_name]

    # Determine result
    if entry.rank == 0:
      # Scalar references that are not pass-by-value must be dereferenced
      if entry.pass_by_value:
        cxx_lvalue = cxx_name
      else:
        cxx_lvalue = f"*{cxx_name}"
    else:
      # Get the size of each dimension, except the outermost
      sizes = [self.get_size(ref, i) for i in range(1, entry.rank)]

      # Get the lower bounds of each dimension
      lbounds = [self.get_lbound(ref, i) for i in range(1, entry.rank+1)]

      # Translate each index
      cxx_indices = [self.tr_expr(ind) for ind in indices[-1]]

      # Calculate the 1D index
      cxx_offsets = []
      for i in range(entry.rank):
        offset = f"(({cxx_indices[i]})-{lbounds[i]})"
        for outer_size in sizes[0:i]:
          offset = f"{offset}*{outer_size}"
        cxx_offsets.append(offset)
      cxx_index = " + ".join(cxx_offsets)

      cxx_lvalue = f"{cxx_name}[{cxx_index}]"

    return cxx_lvalue

  def get_bound(self, lower: bool, ref: Reference, dim: int) -> str:
    '''Return the array lower/upper bound of the given Reference in
    the specified dimension.'''

    # Determine C++ name for the bound
    (sig, _indices) = ref.get_signature_and_indices()
    f_name = str(sig).lower()
    prefix = "LBOUND" if lower else "UBOUND"
    cxx_name = prefix + str(dim) + "_" + f_name.replace("%", "_DOT_")

    # TODO: At the moment, we always use the envrionment to obtain
    # the lower/upper bound. However, in some cases, we might know
    # the bound as a compile-time constant and it would be more
    # efficient to return that constant directly (assuming that the
    # bounds of the array do not change during execution of the
    # translated code).

    # Add environment entry if not already present
    if cxx_name not in self.env:
      # Construct lbound/unbound intrinsic call
      if len(sig) == 1:
        arg = Reference(ref.symbol)
      else:
        arg = StructureReference.create(ref.symbol, list(sig)[1:])
      arg = IntrinsicCall.create(
              IntrinsicCall.Intrinsic.LBOUND if lower
              else IntrinsicCall.Intrinsic.UBOUND,
              [arg, Literal(str(dim), ScalarType.integer_type())])
      # Extend environment
      self.env[cxx_name] = EnvEntry(
                             rank=0,
                             intrinsic_type=ScalarType.Intrinsic.INTEGER,
                             precision=ScalarType.Precision.UNDEFINED,
                             value=arg,
                             pass_by_value=True)

    return cxx_name

  def get_lbound(self, ref: Reference, dim: int) -> str:
    '''Return the array lower bound of the given Reference in
    the specified dimension.'''
    return self.get_bound(True, ref, dim)

  def get_ubound(self, ref: Reference, dim: int) -> str:
    '''Return the array upper bound of the given Reference in
    the specified dimension.'''
    return self.get_bound(False, ref, dim)

  def get_size(self, ref: Reference, dim: int) -> str:
    '''Return the array size of the given Reference in
    the specified dimension.'''

    # Determine C++ name for the size
    (sig, _indices) = ref.get_signature_and_indices()
    f_name = str(sig).lower()
    cxx_name = "SIZE" + str(dim) + "_" + f_name.replace("%", "_DOT_")

    # Extend the C++ local variable declarations
    if cxx_name not in self.cxx_locals:
      b = self.opts.bytes_in_integer
      if   b == 1: cxx_type = "int8_t"
      elif b == 2: cxx_type = "int16_t"
      elif b == 4: cxx_type = "int32_t"
      else:        cxx_type = "int64_t"
      lbound = self.get_lbound(ref, dim)
      ubound = self.get_ubound(ref, dim)
      self.cxx_locals[cxx_name] = (
          f"{cxx_type} {cxx_name} = 1+{ubound}-{lbound};")

    return cxx_name

  def tr_literal(self, lit: Literal) -> str:
    '''Translate a Fortran literal to C++.'''
    # Separate the number (or truth value) and the kind
    (num, _, kind) = lit.value.lower().partition("_")

    # Handle logicals
    if num in ["true", "false"]:
      num = "1" if num == "true" else "0"
      if   kind in ["1", "logical8"]:  kind = "int8_t"
      elif kind in ["2", "logical16"]: kind = "int16_t"
      elif kind in ["4", "logical32"]: kind = "int32_t"
      elif kind in ["8", "logical64"]: kind = "int64_t"
      else:
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = lit,
          routine_name = self.routine.name,
          description = f"Unhandled logical literal kind '{kind}'."))
      # Continue through integer path

    # Extract the sign if there is one
    s = ""
    if num[0:1] == "-":
      s = "-"
      num = num[1:]

    # Handle integers
    if num and num.isdigit():
      # If no kind specified, use the default
      if not kind:
        kind = str(self.opts.bytes_in_integer)
      # Determine C++ type
      if   kind in ["1", "int8", "c_int8_t"]:   t = "int8_t"
      elif kind in ["2", "int16", "c_int16_t"]: t = "int16_t"
      elif kind in ["4", "int32", "c_int32_t"]: t = "int32_t"
      elif kind in ["8", "int64", "c_int64_t"]: t = "int64_t"
      else:
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = lit,
          routine_name = self.routine.name,
          description = f"Unhandled integer literal kind '{kind}'."))
      # Return explicitly sized C++ integer literal
      return f"{t}{{{s}{num}}}"

    # Handle reals
    if re.fullmatch(r'(\d+\.\d*|\.\d+|\d+[ed][+-]?\d+)', num):
      # If no kind specified, use the default
      if not kind:
        kind = str(self.opts.bytes_in_real)
      # Determine C++ literal suffix
      if   kind in ["4", "real32", "c_float"]:  suffix = "f"
      elif kind in ["8", "real64", "c_double"]: suffix = ""
      else:
        raise FortranToCxxError(StompMessage(
          code = StompMessageCode.CxxTranslationError,
          node = lit,
          routine_name = self.routine.name,
          description = f"Unhandled real literal kind '{kind}'."))
      # Handle Fortran's double precision exponent syntax
      num = num.replace("d", "e")
      # Return C++ floating-point literal with appropriate suffix
      return f"{s}{num}{suffix}"

    raise FortranToCxxError(StompMessage(
      code = StompMessageCode.CxxTranslationError,
      node = lit,
      routine_name = self.routine.name,
      description = f"Unhandled literal in C++ backend '{lit}'."))

  def tr_paren_expr(self, expr: DataNode) -> str:
    '''Translate a Fortran expression to a parenthesised C++ expression.'''
    # Omit parenthesis in some cases to improve code clarity a bit
    cxx_expr = self.tr_expr(expr)
    if isinstance(expr, (Literal, Reference)): return cxx_expr
    return f"({cxx_expr})"

  def tr_expr(self, e: DataNode) -> str:
    '''Translate a Fortran expression to C++.'''
    # Literal
    if isinstance(e, Literal): return self.tr_literal(e)

    # Reference
    if isinstance(e, Reference): return self.tr_reference(e)

    # UnaryOperation
    if isinstance(e, UnaryOperation):
        cxx_arg = self.tr_paren_expr(e.operand)
        if e.operator == UnaryOperation.Operator.MINUS:
          return f"-{cxx_arg}"
        elif e.operator == UnaryOperation.Operator.PLUS:
          return cxx_arg
        else:
          raise FortranToCxxError(StompMessage(
            code = StompMessageCode.CxxTranslationError,
            node = e,
            routine_name = self.routine.name,
            description = f"Unhandled unary operator '{e.operator}'."))

    # BinaryOperation
    if isinstance(e, BinaryOperation):
        (left, right) = e.operands
        cxx_left = self.tr_paren_expr(left)
        cxx_right = self.tr_paren_expr(right)
        if   e.operator == BinaryOperation.Operator.ADD:  op = "+"
        elif e.operator == BinaryOperation.Operator.SUB:  op = "-"
        elif e.operator == BinaryOperation.Operator.MUL:  op = "*"
        elif e.operator == BinaryOperation.Operator.DIV:  op = "/"
        elif e.operator == BinaryOperation.Operator.AND:  op = "&&"
        elif e.operator == BinaryOperation.Operator.OR:   op = "||"
        elif e.operator == BinaryOperation.Operator.EQV:  op = "=="
        elif e.operator == BinaryOperation.Operator.NEQV: op = "!="
        elif e.operator == BinaryOperation.Operator.EQ:   op = "=="
        elif e.operator == BinaryOperation.Operator.NE:   op = "!="
        elif e.operator == BinaryOperation.Operator.GT:   op = ">"
        elif e.operator == BinaryOperation.Operator.LT:   op = "<"
        elif e.operator == BinaryOperation.Operator.GE:   op = ">="
        elif e.operator == BinaryOperation.Operator.LE:   op = "<="
        else:
          raise FortranToCxxError(StompMessage(
            code = StompMessageCode.CxxTranslationError,
            node = e,
            routine_name = self.routine.name,
            description = f"Unhandled binary operator '{e.operator}'."))
        return f"{cxx_left} {op} {cxx_right}"

    # IntrinsicCall
    if isinstance(e, IntrinsicCall):
      # Unary ABS
      if e.intrinsic == IntrinsicCall.Intrinsic.ABS:
        cxx_arg = self.tr_paren_expr(e.arguments[0])
        return f"abs({cxx_arg})"

      # Binary intrinsics
      if (e.intrinsic in [IntrinsicCall.Intrinsic.SHIFTL,
                          IntrinsicCall.Intrinsic.SHIFTA,
                          IntrinsicCall.Intrinsic.IAND,
                          IntrinsicCall.Intrinsic.IOR,
                          IntrinsicCall.Intrinsic.IEOR,
                          IntrinsicCall.Intrinsic.MOD]):
        cxx_left = self.tr_paren_expr(e.children[1])
        cxx_right = self.tr_paren_expr(e.children[2])
        if   e.intrinsic == IntrinsicCall.Intrinsic.SHIFTL:
          return f"{cxx_left} << {cxx_right}"
        elif e.intrinsic == IntrinsicCall.Intrinsic.SHIFTA:
          return f"{cxx_left} >> {cxx_right}"
        elif e.intrinsic == IntrinsicCall.Intrinsic.IAND:
          return f"{cxx_left} & {cxx_right}"
        elif e.intrinsic == IntrinsicCall.Intrinsic.IOR:
          return f"{cxx_left} | {cxx_right}"
        elif e.intrinsic == IntrinsicCall.Intrinsic.IEOR:
          return f"{cxx_left} ^ {cxx_right}"
        elif e.intrinsic == IntrinsicCall.Intrinsic.MOD:
          return f"{cxx_left} % {cxx_right}"

      # N-ary min/max
      if (
          e.intrinsic in [IntrinsicCall.Intrinsic.MIN,
                          IntrinsicCall.Intrinsic.MAX]
          and len(e.arguments) > 0
      ):
        cxx_args = [self.tr_expr(arg) for arg in e.arguments]
        reduced = cxx_args[0]
        for arg in cxx_args[1:]:
          if e.intrinsic == IntrinsicCall.Intrinsic.MIN:
            reduced = f"min({reduced}, {arg})"
          elif e.intrinsic == IntrinsicCall.Intrinsic.MAX:
            reduced = f"max({reduced}, {arg})"
        return reduced

      # Array bounds intrinsics. We only support the case where the array
      # argument is a Reference and the dim argument is an integer literal.
      if (
          e.intrinsic in [IntrinsicCall.Intrinsic.LBOUND,
                          IntrinsicCall.Intrinsic.UBOUND]
          and isinstance(e.argument_by_name("array"), Reference)
          and isinstance(e.argument_by_name("dim"), Literal)
          and not e.argument_by_name("kind")
      ):
        arr = e.argument_by_name("array")
        dim = e.argument_by_name("dim")
        is_lower = e.intrinsic == IntrinsicCall.Intrinsic.LBOUND
        if dim.value.isdigit():
          return self.get_bound(is_lower, arr, int(dim.value))

      # Array size intrinsic. This is only supported when the array
      # argument is a Reference. The dim argument is optional but, if
      # provided, we need to be able to determine the rank of the array
      # via the datatype of the Reference.
      if (
          e.intrinsic == IntrinsicCall.Intrinsic.SIZE
          and isinstance(e.argument_by_name("array"), Reference)
          and not e.argument_by_name("kind")
      ):
        arr = e.argument_by_name("array")
        dim = e.argument_by_name("dim")
        if dim:
          if isinstance(dim, Literal) and dim.value.isdigit():
            return self.get_size(arr, int(dim.value))
        else:
          # If no dimension is provided, we compute the product of all
          # dimension sizes.
          if isinstance(arr.datatype, ArrayType):
            rank = len(arr.datatype.shape)
            product = self.get_size(arr, 1)
            for i in range(2, rank+1):
              size = self.get_size(arr, i)
              product = f"{size} * {product}"
            return product

      # INT conversion intrinsic
      if e.intrinsic == IntrinsicCall.Intrinsic.INT:
        val = e.argument_by_name("a")
        kind = e.argument_by_name("kind")
        if kind is None: kind = self.opts.bytes_in_integer
        cxx_type = tr_int_kind(kind)
        if cxx_type:
          cxx_val = self.tr_expr(val)
          return f"static_cast<{cxx_type}>({cxx_val})"

      # REAL conversion intrinsic
      if e.intrinsic == IntrinsicCall.Intrinsic.REAL:
        val = e.argument_by_name("a")
        kind = e.argument_by_name("kind")
        if kind is None: kind = self.opts.bytes_in_real
        cxx_type = tr_real_kind(kind)
        if cxx_type:
          cxx_val = self.tr_expr(val)
          return f"static_cast<{cxx_type}>({cxx_val})"

      raise FortranToCxxError(StompMessage(
        code = StompMessageCode.CxxTranslationError,
        node = e,
        routine_name = self.routine.name,
        description = f"Unhandled intrinsic call '{e}'."))

    # Fall-through: raise an exception
    raise FortranToCxxError(StompMessage(
      code = StompMessageCode.CxxTranslationError,
      node = e,
      routine_name = self.routine.name,
      description = f"Unhandled expression '{e}'."))

  def tr_stmt(self, s: Statement) -> str:
    '''Translate a Fortran statement to C++.'''
    # Assignments
    if (isinstance(s, Assignment) and isinstance(s.lhs, Reference)):
      cxx_lhs = self.tr_reference(s.lhs)
      cxx_rhs = self.tr_expr(s.rhs)
      return self.indent(f"{cxx_lhs} = {cxx_rhs};")

    # Schedule
    if isinstance(s, Schedule):
      return "\n".join([self.tr_stmt(stmt) for stmt in s.children])

    # IfBlock
    if isinstance(s, IfBlock):
      output = []
      first = True
      for (cond, body) in if_else_chain(s):
        # Handle condition
        if first:
          clause = "if"
        elif cond:
          clause = "else if"
        else:
          clause = "else {"
        if cond:
          cxx_cond = self.tr_expr(cond)
          clause = f"{clause} ({cxx_cond}) {{"
        output.append(self.indent(clause))
        # Handle body
        self.cxx_indent_level += 2
        cxx_body = self.tr_stmt(body)
        self.cxx_indent_level -= 2
        output.append(cxx_body)
        output.append(self.indent("}"))
        first = False
      return "\n".join(output)

    # Loop
    if isinstance(s, Loop):
      cxx_var = self.tr_reference(s.variable_reference)
      cxx_start = self.tr_expr(s.start_expr)
      cxx_stop = self.tr_expr(s.stop_expr)
      cxx_step = self.tr_expr(s.step_expr)
      self.cxx_indent_level += 2
      cxx_body = self.tr_stmt(s.loop_body)
      self.cxx_indent_level -= 2
      # See if sign of step is statically known
      if isinstance(s.step_expr, Literal):
        try:
          step_is_positive = int(s.step_expr.value) >= 0
        except ValueError:
          step_is_positive = None
      # Loop termination condition
      if step_is_positive is True:
        cxx_stop_cond = f"{cxx_var} <= {cxx_stop}"
      elif step_is_positive is False:
        cxx_stop_cond = f"{cxx_var} >= {cxx_stop}"
      else:
        cxx_stop_cond = (f"{cxx_step} > 0 ? "
                         f"{cxx_var} <= {cxx_stop} : "
                         f"{cxx_var} >= {cxx_stop}")
      output = [
        self.indent(f"for ({cxx_var} = {cxx_start}; "
                    f"{cxx_stop_cond}; "
                    f"{cxx_var} += {cxx_step}) {{"),
        cxx_body,
        self.indent("}")]
      return "\n".join(output)

    # WhileLoop
    if isinstance(s, WhileLoop):
      cxx_cond = self.tr_expr(s.condition)
      self.cxx_indent_level += 2
      cxx_body = self.tr_stmt(s.loop_body)
      self.cxx_indent_level += 2
      output = [
        self.indent(f"while ({cxx_cond}) {{"),
        cxx_body,
        self.indent("}")]
      return "\n".join(output)

    # Fall-through: raise an exception
    raise FortranToCxxError(StompMessage(
      code = StompMessageCode.CxxTranslationError,
      node = s,
      routine_name = self.routine.name,
      description = f"Unhandled statement '{s}'."))


# Translation helper functions
# ----------------------------


def tr_int_kind(kind: int | Literal | Reference):
  '''Translate Fortran integer kind to C++ type.'''
  if isinstance(kind, Reference) and kind.symbol.is_constant:
    kind = kind.symbol.initial_value
  if isinstance(kind, int):
    if   kind == 1: return "int8_t"
    elif kind == 2: return "int16_t"
    elif kind == 4: return "int32_t"
    elif kind == 8: return "int64_t"
  elif isinstance(kind, Literal):
    if   kind.value == "1": return "int8_t"
    elif kind.value == "2": return "int16_t"
    elif kind.value == "4": return "int32_t"
    elif kind.value == "8": return "int64_t"
  elif isinstance(kind, Reference):
    if   kind.name in ["int8",  "c_int8_t",  "logical8"]:  return "int8_t"
    elif kind.name in ["int16", "c_int16_t", "logical16"]: return "int16_t"
    elif kind.name in ["int32", "c_int32_t", "logical32"]: return "int32_t"
    elif kind.name in ["int64", "c_int64_t", "logical64"]: return "int64_t"
  return None


def tr_real_kind(kind: int | Literal | Reference):
  '''Translate Fortran real kind to C++ type.'''
  if isinstance(kind, Reference) and kind.symbol.is_constant:
    kind = kind.symbol.initial_value
  if isinstance(kind, int):
    if   kind == 4: return "float"
    elif kind == 8: return "double"
  elif isinstance(kind, Literal):
    if   kind.value == "4": return "float"
    elif kind.value == "8": return "double"
  elif isinstance(kind, Reference):
    if   kind.name in ["real32", "c_float"]: return "float"
    elif kind.name in ["real64", "c_double"]: return "double"
  return None


# PSyIR helper functions
# ----------------------


def default_integer_kind() -> IntrinsicCall:
  '''Create a PSyIR expression that calls kind() on the integer literal 0.
  '''
  zero = Literal("0", ScalarType.integer_type())
  return IntrinsicCall.create(IntrinsicCall.Intrinsic.KIND, [zero])


def default_real_kind() -> IntrinsicCall:
  '''Create a PSyIR expression that calls kind() on the real literal 0.0.
  '''
  zero = Literal("0.0", ScalarType.real_type())
  return IntrinsicCall.create(IntrinsicCall.Intrinsic.KIND, [zero])


def stop_if(condition: DataNode, message: str) -> IfBlock:
  '''Return an IfBlock that executes a Fortran STOP statement with
  the given message if the given condition is true.'''
  # Escape any embedded quotes so the supplied message remains a
  # single literal. Also split message over multiple lines.
  message = message.replace("'", "''")
  chunks = textwrap.wrap(message, width=60)
  message = " &\n&".join(chunks)
  stop_stmt = Stop_Stmt(f"STOP '{message}'")
  stop_block = Fparser2CodeBlock([stop_stmt], CodeBlock.Structure.STATEMENT)
  return IfBlock.create(condition, [stop_block])


def not_equal(lhs: DataNode, rhs: DataNode) -> BinaryOperation:
  '''Create a PSyIR expression that compares two expressions for
  disequality.'''
  return BinaryOperation.create(BinaryOperation.Operator.NE, lhs, rhs)
