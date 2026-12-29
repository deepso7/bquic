# Third-party notices

## Blood

`pkg/bquic/aes.blood` is adapted from `std/crypto/aes.blood`, and `client.blood`, `message.blood`,
`secrets.blood`, `server.blood`, `server_config.blood` and `server_message.blood` in `pkg/bquic/tls`
from `pkg/tls/handshake.blood` and `client.blood`, `server.blood`, `server_wire.blood` and
`wire.blood` in `pkg/tls/handshake`, in [Blood](https://github.com/anomalyco/blood) at commit
`5bb951ca797fef0d9739e72dbc77c32522b5405b`.

In `pkg/bquic/h3`, `types.blood`, `frame.blood`, `huffman.blood`, `qpack.blood` and `validate.blood` are adapted from
the files of the same names in `pkg/http/h3`, and `validate.blood` also from `pkg/http/http.blood`,
`pkg/http/h1/chunked.blood` and `pkg/http/h2/fields.blood`, in Blood v0.0.26, commit
`5e39bf1df33b6f948a10ad29dc8060682bf0233d`. Some of their tests are too.

```
MIT License

Copyright (c) 2026 Anomaly

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
