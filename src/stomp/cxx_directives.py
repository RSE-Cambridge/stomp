# SPDX-License-Identifier: BSD-3-Clause

'''This module handles "!$stomp cxx" directives.'''

from pathlib import Path
from psyclone.line_length import FortLineLength
from psyclone.psyir.backend.fortran import FortranWriter
from psyclone.psyir.nodes import Node
from stomp.openmp_directives import OpenMPDirective
from stomp.message import StompLogger
from stomp.fortran_to_cxx import \
    FortranToCxx, FortranToCxxOptions, FortranToCxxError, TargetLang


def handle_cxx_directives(psyir: Node, output_file_name: str) -> list[str]:
  '''Translate the bodies of `!$stomp cxx` directives to C++ and
  generate C++ sources files holding them. Replace the directives
  with Fortran calls to the C++ code in a new Fortran file.
  Returns a list of files generated.'''

  cxx_counter = 0
  output_prefix = Path(output_file_name).with_suffix("")
  generated_files = []

  # Generate C++ code for each "cxx" directive
  for d in psyir.walk(OpenMPDirective):
    if d.is_stomp_directive and "cxx" in d.clauses:
      if "end" in d.clauses:
        # Remove directive
        d.detach()
        continue
      # Translate directive body to C++
      version = f"_{cxx_counter}" if cxx_counter else ""
      opts = FortranToCxxOptions(
               cxx_file_name    = str(output_prefix) + version + ".cxx",
               cxx_func_name    = str(output_prefix.name) + version,
               bytes_in_integer = 4,
               bytes_in_real    = 4,
               target_lang      = TargetLang.CXX)
      try:
          FortranToCxx(opts).translate(d.get_body())
      except FortranToCxxError as err:
          StompLogger.add_msg(err.msg)
          return []
      cxx_counter = cxx_counter + 1
      generated_files.append(opts.cxx_file_name)
      # Remove directive
      d.detach()

  # Generate modified Fortran code
  if cxx_counter:
    writer = FortranWriter()
    fortran_code = writer(psyir)
    fortran_code = FortLineLength().process(fortran_code)
    Path(output_file_name).write_text(fortran_code, encoding="utf-8")
    generated_files.append(output_file_name)
    return generated_files

  return []
