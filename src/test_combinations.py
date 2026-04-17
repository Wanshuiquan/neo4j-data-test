from query_template import (
    regular1, regular2, regular3, regular4, regular5,
    pattern1, pattern2, pattern3, pattern4, pattern5,
    pattern6, pattern7, pattern8, pattern9, pattern10,
    pattern11, pattern12
)

def test_combinations():
    combinations = [
        (regular, pattern)
        for regular in [regular1, regular2, regular3, regular4, regular5]
        for pattern in [
            pattern1, pattern2, pattern3, pattern4, pattern5,
            pattern6, pattern7, pattern8, pattern9, pattern10,
            pattern11, pattern12
        ]
    ]

    for regular, pattern in combinations:
        try:
            print(f"\nTesting {regular.__name__} with {pattern.__name__}:")
            query = regular(
                'StartLabel', 'EndLabel', pattern,
                'relA', 'relB', 'relC', 'prop1', 'prop2', 10.0
            )
            print(query)
        except Exception as e:
            print(f"Error testing {regular.__name__} with {pattern.__name__}: {e}")

if __name__ == "__main__":
    test_combinations()