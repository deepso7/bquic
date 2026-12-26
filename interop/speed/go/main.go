// Usage: `speed-go server|perf ADDRESS CERT.PEM KEY.PEM`, or `speed-go client ADDRESS ROOT.PEM TASK COUNT`, all
// on quic-go. The clients of `perf` are msquic's `secnetperf`. Also `speed-go relay`, see relay.go, and `speed-go certificates FOLDER`.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"time"

	"github.com/quic-go/quic-go"
)

var block = make([]byte, 65536)

func main() {
	args := os.Args[1:]
	err := errors.New("usage: speed-go server | perf | client | relay | certificates")
	switch {
	case len(args) == 4 && args[0] == "server":
		err = serve(args[1], args[2], args[3], "speed", work)
	case len(args) == 4 && args[0] == "perf":
		err = serve(args[1], args[2], args[3], "perf", respond)
	case len(args) == 5 && args[0] == "client":
		err = run(args[1], args[2], args[3], args[4])
	case len(args) > 1 && args[0] == "relay":
		err = relay(args[1:])
	case len(args) == 2 && args[0] == "certificates":
		err = certificates(args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func serve(address, cert, key, protocol string, work func(*quic.Stream)) error {
	identity, err := tls.LoadX509KeyPair(cert, key)
	if err != nil {
		return err
	}
	listener, err := quic.ListenAddr(address, &tls.Config{Certificates: []tls.Certificate{identity}, NextProtos: []string{protocol}}, nil)
	if err != nil {
		return err
	}
	fmt.Println("listening")
	for {
		connection, err := listener.Accept(context.Background())
		if err != nil {
			return err
		}
		go func() {
			for {
				stream, err := connection.AcceptStream(context.Background())
				if err != nil {
					return
				}
				go work(stream)
			}
		}()
	}
}

func work(stream *quic.Stream) {
	defer stream.Close()
	buffer := make([]byte, 65536)
	if _, err := io.ReadFull(stream, buffer[:1]); err != nil {
		return
	}
	switch buffer[0] {
	case 'd':
		if _, err := io.ReadFull(stream, buffer[:8]); err == nil {
			write(stream, binary.BigEndian.Uint64(buffer))
		}
	case 'u':
		got := count(stream, buffer)
		stream.Write(binary.BigEndian.AppendUint64(nil, got))
	default:
		len := 1
		for {
			n, err := stream.Read(buffer[len:])
			stream.Write(buffer[:len+n])
			len = 0
			if err != nil {
				return
			}
		}
	}
}

// The first 8 bytes say how much to send back, once the client has sent the rest.
func respond(stream *quic.Stream) {
	defer stream.Close()
	var size [8]byte
	if _, err := io.ReadFull(stream, size[:]); err != nil {
		return
	}
	if _, err := io.Copy(io.Discard, stream); err == nil {
		write(stream, binary.BigEndian.Uint64(size[:]))
	}
}

func write(stream io.Writer, size uint64) error {
	for size > 0 {
		n, err := stream.Write(block[:min(size, uint64(len(block)))])
		if err != nil {
			return err
		}
		size -= uint64(n)
	}
	return nil
}

func count(stream io.Reader, buffer []byte) (got uint64) {
	for {
		n, err := stream.Read(buffer)
		got += uint64(n)
		if err != nil {
			return got
		}
	}
}

func run(address, root, task, number string) error {
	size, err := strconv.ParseUint(number, 10, 64)
	if err != nil {
		return err
	}
	pem, err := os.ReadFile(root)
	if err != nil {
		return err
	}
	roots := x509.NewCertPool()
	roots.AppendCertsFromPEM(pem)
	config := &tls.Config{ServerName: "localhost", RootCAs: roots, NextProtos: []string{"speed"}}
	connection, err := quic.DialAddr(context.Background(), address, config, nil)
	if err != nil {
		return err
	}
	defer connection.CloseWithError(0, "done")
	buffer := make([]byte, 65536)
	echo := append([]byte("e"), block[:100]...)
	if err := request(connection, echo, 0, 101, buffer); err != nil {
		return err
	}
	started := time.Now()
	switch task {
	case "download":
		err = request(connection, binary.BigEndian.AppendUint64([]byte("d"), size), 0, size, buffer)
	case "upload":
		err = request(connection, []byte("u"), size, 8, buffer)
	case "many":
		for i := uint64(0); i < size && err == nil; i++ {
			err = request(connection, echo, 0, 101, buffer)
		}
	default:
		err = errors.New("no such task")
	}
	if err == nil {
		fmt.Println(time.Since(started).Microseconds())
	}
	return err
}

// Sends `head` and `body` more bytes on a new stream, and counts what comes back.
func request(connection *quic.Conn, head []byte, body, reply uint64, buffer []byte) error {
	stream, err := connection.OpenStreamSync(context.Background())
	if err != nil {
		return err
	}
	if _, err := stream.Write(head); err != nil {
		return err
	}
	if err := write(stream, body); err != nil {
		return err
	}
	stream.Close()
	if got := count(stream, buffer); got != reply {
		return fmt.Errorf("%d bytes came, not %d", got, reply)
	}
	return nil
}
