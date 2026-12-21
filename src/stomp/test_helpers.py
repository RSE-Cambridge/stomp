# SPDX-License-Identifier: BSD-3-Clause

import subprocess
import sys
import tempfile
from typing import List
from pathlib import Path
from psyclone.errors import InternalError
from psyclone.configuration import Config
from psyclone.psyir.frontend.fortran import FortranReader
from stomp.openmp_directives import OpenMPDirective
from stomp.message import StompLogger, StompMessageCode
from stomp.module_spec_directives import parse_module_spec_directives
from stomp.main import main


# Shorthand for message codes
Msg = StompMessageCode

def load_fortran(code: str):
    '''Load the given Fortran code.'''

    # Avoid loading the PSyclone config file
    Config.get(do_not_load_file=True)

    # Clear messages
    StompLogger.clear()

    # Re-initialise "enable_caching" property
    OpenMPDirective.enable_caching = False

    # Load Fortran code
    fortran_reader = FortranReader(
        resolve_modules=True,
        ignore_comments=False,
        ignore_directives=False,
        conditional_openmp_statements=True,
        free_form=True
    )
    try:
        psyir = fortran_reader.psyir_from_source(code)
    except (InternalError, ValueError, IOError) as err:
        print(f"Failed to create PSyIR from source "
              f"due to: {str(err)}", file=sys.stderr)
        assert False
    return psyir
  

def stomp_test(code: str,
               expected_msgs: List[StompMessageCode],
               infer: bool = False,
               check_bounds: bool = False):
    '''Function to check that the given code yeilds the given messages.'''
    # Load Fortran code
    psyir = load_fortran(code)
    parse_module_spec_directives(code, psyir)

    # Invoke the tool
    main(psyir, infer=infer, check_bounds=check_bounds)

    # Check messages
    msgs = [msg.code for msg in StompLogger.get_messages()]
    assert msgs == expected_msgs


def cxx_test(code: str):
    '''Function to check that the given code gives the same result
    with and without C++ code generation enabled.'''
    # Load Fortran code
    psyir = load_fortran(code)

    # Create temporary file to hold baseline code
    with tempfile.NamedTemporaryFile(mode="w+",
                                     encoding="utf-8",
                                     suffix=".f90",
                                     delete=False) as baseline_file:
        baseline_file.write(code)

    # Invoke the tool with a temporary output file name
    with tempfile.NamedTemporaryFile(suffix=".f90",
                                     delete=False) as cxx_file:
        main(psyir, gen_cxx=cxx_file.name)

        # Compile baseline Fortran code
        baseline_exe = Path(baseline_file.name).with_suffix(".exe")
        baseline_compile = subprocess.run(
            ["gfortran", baseline_file.name, "-o", baseline_exe],
            capture_output=True,
            text=True
        )
        assert baseline_compile.returncode == 0

    # Compile generated C++ code
    cxx_src = Path(cxx_file.name).with_suffix(".cxx")
    cxx_exe = Path(cxx_file.name).with_suffix(".exe")
    cxx_compile = subprocess.run(
        ["gfortran", baseline_file.name, cxx_src, "-o", cxx_exe],
        capture_output=True,
        text=True
    )
    assert cxx_compile.returncode == 0

    # Run baseline
    baseline_run = subprocess.run(
        [baseline_exe],
        capture_output=True,
        text=True
    )
    assert baseline_run.returncode == 0

    # Run C++-generated version
    cxx_run = subprocess.run(
        [cxx_exe],
        capture_output=True,
        text=True
    )
    assert cxx_run.returncode == 0

    # Compare outputs
    assert baseline_run.stdout == cxx_run.stdout
