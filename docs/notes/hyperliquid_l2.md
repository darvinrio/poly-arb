Replacement for `l2book`
subscribe by : `{"type": "l2", "c": "<coin>"}`
eg: `{"type": "l2", "c": "#19251"}`

first message is current orderbook snapshot: 

```json
{
  "channel": "l2",
  "data": {
    "s": {
      "coin": "#19251",
      "time": 1788951795509,
      "levels": [
        [
          { "px": "0.44105", "sz": "197.0", "n": 4 },
          { "px": "0.441", "sz": "23.0", "n": 1 },
          { "px": "0.43912", "sz": "10.0", "n": 1 },
          { "px": "0.43905", "sz": "23.0", "n": 1 },
          { "px": "0.439", "sz": "73.0", "n": 2 },
          { "px": "0.43683", "sz": "190.0", "n": 1 },
          { "px": "0.436", "sz": "500.0", "n": 1 },
          { "px": "0.43561", "sz": "397.0", "n": 2 },
          { "px": "0.4356", "sz": "286.0", "n": 1 },
          { "px": "0.43499", "sz": "55.0", "n": 1 },
          { "px": "0.43459", "sz": "185.0", "n": 1 },
          { "px": "0.4344", "sz": "50.0", "n": 1 },
          { "px": "0.4327", "sz": "113.0", "n": 1 },
          { "px": "0.43001", "sz": "100.0", "n": 1 },
          { "px": "0.43", "sz": "150.0", "n": 1 },
          { "px": "0.42983", "sz": "200.0", "n": 1 },
          { "px": "0.42467", "sz": "227.0", "n": 1 },
          { "px": "0.42445", "sz": "227.0", "n": 1 },
          { "px": "0.39179", "sz": "200.0", "n": 1 },
          { "px": "0.019", "sz": "1600.0", "n": 1 }
        ],
        [
          { "px": "0.44262", "sz": "271.0", "n": 2 },
          { "px": "0.44478", "sz": "38.0", "n": 1 },
          { "px": "0.445", "sz": "50.0", "n": 1 },
          { "px": "0.44578", "sz": "19.0", "n": 1 },
          { "px": "0.44678", "sz": "19.0", "n": 1 },
          { "px": "0.44683", "sz": "145.0", "n": 1 },
          { "px": "0.44684", "sz": "150.0", "n": 1 },
          { "px": "0.447", "sz": "163.0", "n": 1 },
          { "px": "0.44778", "sz": "19.0", "n": 1 },
          { "px": "0.448", "sz": "50.0", "n": 1 },
          { "px": "0.44807", "sz": "225.0", "n": 1 },
          { "px": "0.4484", "sz": "20.0", "n": 1 },
          { "px": "0.44988", "sz": "252.0", "n": 1 },
          { "px": "0.44989", "sz": "55.0", "n": 1 },
          { "px": "0.45", "sz": "700.0", "n": 2 },
          { "px": "0.45984", "sz": "111.0", "n": 1 },
          { "px": "0.45999", "sz": "100.0", "n": 1 },
          { "px": "0.46133", "sz": "200.0", "n": 1 },
          { "px": "0.46474", "sz": "200.0", "n": 1 },
          { "px": "0.46803", "sz": "222.0", "n": 1 }
        ]
      ]
    }
  }
}

```

from then:

if no update:
```json
{
  "channel": "l2",
  "data": {
    "u": { "c": "#19251", "t": 1788951796108, "l": [[], []], "r": [[], []] }
  }
}
```

if level adjusted:
```json
{
  "channel": "l2",
  "data": {
    "u": {
      "c": "#19251",
      "t": 1788952000764,
      "l": [[{ "p": "0.43912", "s": "10.0" }], []],
      "r": [[], []]
    }
  }
}
```

if level removed:
```json
{
  "channel": "l2",
  "data": {
    "u": {
      "c": "#19251",
      "t": 1788952050272,
      "l": [[], []],
      "r": [[2], []]
    }
  }
}
```
- in above example 2nd level removed.
- levels start from 0. 

multiple operations can be batched into a single message. 

eg: 
```json
{
  "channel": "l2",
  "data": {
    "u": {
      "c": "#19251",
      "t": 1788952081656,
      "l": [
        [
          { "p": "0.019", "s": "1600.0" },
          { "p": "0.011", "s": "22727.0" }
        ],
        []
      ],
      "r": [[5, 2], []]
    }
  }
}
```

## compressed deltas (since 2026-11-13)

Since 2026-11-13 the venue sometimes sends the delta as one compressed blob
under `data.c` instead of under `data.u`. The blob is standard base64 over a
**raw DEFLATE** stream (RFC 1951, no zlib or gzip wrapper) — the same codec
`fastAssetCtxs` uses, see `docs/hyperliquid/websockets/subscriptions.md`.

Captured from production (a `#426570` DRAW YES delta):

```json
{"channel":"l2","data":{"c":"Vc0xDsIwDAXQu3xWq7KTOE5ylcoTKwMCtip3xyBK1cn6erb/hisGLiVVNQbhhSHWVZW7tV6EcMNY1w33WOOFreUEwjOStMiYTn+VWrX9NH+R9kOxsoMsjHlA1xO4Ex6fykRCHM85ZiZ1n28="}}
```

inflating it:

```python
zlib.decompress(base64.standard_b64decode(payload), -15)
```

yields the ordinary delta (a bare body — no `u` wrapper):

```json
{"c":"#426570","t":1795550978941,"l":[[{"p":"0.07832","s":"180.0"}],[{"p":"0.16658","s":"30.0"},{"p":"0.174","s":"31.0"},{"p":"0.195","s":"31.0"}]],"r":[[2,1,0],[0,1,3,5]]}
```

one bid upsert, three ask upserts and removals `[[2,1,0],[0,1,3,5]]`.

The venue has not promised which variant it compresses, so the feed also
accepts an inflated bare book snapshot (`{"coin","time","levels"}`) and a
`{"s": {...}}` snapshot wrapper. Anything else is undecodable: the feed logs it
and publishes nothing, because a delta applied to a wrong baseline is worse
than a book that waits for the next `l2Book` snapshot.
