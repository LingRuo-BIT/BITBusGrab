"""页面和自动抢票共用的现有 51 座布局。"""

# shortcut: 固定为当前车辆布局，接入其他车型时按服务端车型选择布局。
SEAT_LAYOUT = [
    [1, None, None, None, 2],
    [3, 4, None, 5, 6],
    [7, 8, None, 9, 10],
    [11, 12, None, 13, 14],
    [15, 16, None, 17, 18],
    [19, 20, None, 21, 22],
    [23, 24, None, 25, 26],
    [27, 28, None, None, None],
    [29, 30, None, None, None],
    [31, 32, None, 33, 34],
    [35, 36, None, 37, 38],
    [39, 40, None, 41, 42],
    [43, 44, None, 45, 46],
    [47, 48, 49, 50, 51],
]
DISABLED_SEATS = {1, 2, 49}


def adjacent_pairs(seat_ids):
    available = set(seat_ids) - DISABLED_SEATS
    return [
        (left, right)
        for row in SEAT_LAYOUT
        for left, right in zip(row, row[1:])
        if left is not None and right is not None
        and left in available and right in available
    ]
