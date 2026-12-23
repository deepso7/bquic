package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"flag"
	"fmt"
	"math/big"
	random "math/rand/v2"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"time"
)

// What a datagram takes on the wire besides its payload: the IPv4 and UDP headers.
const headers = 28

// A path between one client and a server, the same in both directions.
type path struct {
	delay time.Duration // One way.
	loss  float64       // The part of the datagrams that is dropped.
	rate  float64       // Bytes per second, or 0 for no limit.
	queue float64       // The most bytes that wait for their turn. More are dropped.
	size  int           // Larger payloads are dropped.
	seed  uint64
}

type datagram struct {
	data []byte
	due  time.Time
}

func relay(args []string) error {
	var p path
	flags := flag.NewFlagSet("relay", flag.ExitOnError)
	from := flags.String("from", "", "the address to listen on")
	to := flags.String("to", "", "the server's address")
	rtt := flags.Duration("rtt", 0, "the round-trip time")
	flags.Float64Var(&p.loss, "loss", 0, "the percentage of datagrams to drop")
	mbit := flags.Float64("mbit", 0, "the most Mbit/s, or 0 for no limit")
	flags.Float64Var(&p.queue, "queue", 0, "the most bytes that may wait at that rate")
	flags.IntVar(&p.size, "size", 65535, "the largest payload that passes")
	flags.Uint64Var(&p.seed, "seed", 1, "for the dice")
	flags.Parse(args)
	p.delay, p.loss, p.rate = *rtt/2, p.loss/100, *mbit*1e6/8

	near, err := net.ListenPacket("udp4", *from)
	if err != nil {
		return err
	}
	far, err := net.Dial("udp4", *to)
	if err != nil {
		return err
	}
	near.(*net.UDPConn).SetReadBuffer(4 << 20)
	far.(*net.UDPConn).SetReadBuffer(4 << 20)
	fmt.Println("listening")

	var client atomic.Pointer[net.Addr]
	go p.pass(1, func(buffer []byte) (int, error) {
		n, address, err := near.ReadFrom(buffer)
		if client.Load() == nil && err == nil {
			client.Store(&address)
		}
		return n, err
	}, func(data []byte) { far.Write(data) })
	p.pass(2, far.Read, func(data []byte) { near.WriteTo(data, *client.Load()) })
	return nil
}

// Passes on one direction, in order. The dice depend only on the seed, the direction and how many
// datagrams came before.
func (p path) pass(direction uint64, read func([]byte) (int, error), write func([]byte)) {
	waiting := make(chan datagram, 1<<17)
	go func() {
		for d := range waiting {
			time.Sleep(time.Until(d.due))
			write(d.data)
		}
	}()
	dice := random.New(random.NewPCG(p.seed, direction))
	buffer := make([]byte, 65536)
	var free time.Time // When the bottleneck has sent all it took.
	for {
		n, err := read(buffer)
		if err != nil {
			continue // Such as when the other side has gone.
		}
		now := time.Now()
		if lost := dice.Float64() < p.loss; lost || n > p.size {
			continue
		}
		if free.Before(now) {
			free = now
		}
		if p.rate > 0 {
			if free.Sub(now).Seconds()*p.rate > p.queue {
				continue
			}
			free = free.Add(time.Duration(float64(n+headers) / p.rate * 1e9))
		}
		waiting <- datagram{append([]byte(nil), buffer[:n]...), free.Add(p.delay)}
	}
}

// Writes root.pem, and cert.pem and key.pem for localhost.
func certificates(folder string) error {
	root := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "bquic speed"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	leaf := &x509.Certificate{
		SerialNumber: big.NewInt(2), Subject: pkix.Name{CommonName: "localhost"}, DNSNames: []string{"localhost"},
		NotBefore: root.NotBefore, NotAfter: root.NotAfter,
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	rootKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	rootDER, err := x509.CreateCertificate(rand.Reader, root, root, &rootKey.PublicKey, rootKey)
	if err != nil {
		return err
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leaf, root, &key.PublicKey, rootKey)
	if err != nil {
		return err
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return err
	}
	for name, block := range map[string]*pem.Block{
		"root.pem": {Type: "CERTIFICATE", Bytes: rootDER},
		"cert.pem": {Type: "CERTIFICATE", Bytes: leafDER},
		"key.pem":  {Type: "PRIVATE KEY", Bytes: keyDER},
	} {
		if err := os.WriteFile(filepath.Join(folder, name), pem.EncodeToMemory(block), 0o600); err != nil {
			return err
		}
	}
	return nil
}
