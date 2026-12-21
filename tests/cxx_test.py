# SPDX-License-Identifier: BSD-3-Clause

from stomp.test_helpers import cxx_test


def test_assign_lit():
    code = '''
program cxx_test
  integer :: x
  !$stomp cxx
  x = 10
  !$stomp end cxx
  print *, x
end program
'''
    cxx_test(code)

def test_incr_var():
    code = '''
program cxx_test
  integer :: x
  x = 10
  !$stomp cxx
  x = x + 1
  !$stomp end cxx
  print *, x
end program
'''
    cxx_test(code)
