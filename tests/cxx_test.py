# SPDX-License-Identifier: BSD-3-Clause

from stomp.test_helpers import cxx_test


def test_assign_lit():
    cxx_test('''
program cxx_test
  integer :: x
  !$stomp cxx
  x = 10
  !$stomp end cxx
  print *, x
end program
''')

def test_incr_var():
    cxx_test('''
program cxx_test
  integer :: x
  x = 10
  !$stomp cxx
  x = x + 1
  !$stomp end cxx
  print *, x
end program
''')

def test_loop():
    cxx_test('''
program cxx_test
  integer :: i, total
  !$stomp cxx
  total = 0
  do i = 1, 5
    total = total + i
  end do
  !$stomp end cxx
  print *, total
end program
''')

def test_mod():
    cxx_test('''
program cxx_test
  integer :: n
  !$stomp cxx
  n = 18
  if (mod(n, 3) == 0) then
    n = n / 3
  else
    n = n + 1
  end if
  !$stomp end cxx
  print *, n
end program
''')

def test_array():
    cxx_test('''
program cxx_test
  integer, allocatable :: arr(:)
  arr = [1, 2, 3, 4]
  !$stomp cxx
  arr(1) = 100
  !$stomp end cxx
  print *, arr(1)
end program
''')

def test_sum():
    cxx_test('''
program cxx_test
  integer :: total, i
  integer, allocatable :: arr(:)
  arr = [1, 2, 3, 4]
  !$stomp cxx
  total = 0
  do i = 1, size(arr)
    total = total + arr(i)
  end do
  !$stomp end cxx
  print *, total
end program
''')

def test_case():
    cxx_test('''
program cxx_test
  integer :: code, answer
  code = 2
  !$stomp cxx
  select case (code)
  case (1)
    answer = 11
  case (2)
    answer = 22
  case default
    answer = 0
  end select
  !$stomp end cxx
  print *, answer
end program
''')
