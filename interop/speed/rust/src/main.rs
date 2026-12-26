//! Usage: `speed-rust quinn|s2n server|perf ADDRESS CERT.PEM KEY.PEM`, or `speed-rust quinn|s2n client ADDRESS
//! ROOT.PEM TASK COUNT`. `interop/speed/README.md` has the tasks. Both libraries share the code that does them, but
//! for `crowd`, which only quinn does. The clients of `perf` are msquic's `secnetperf`.

use std::{
    error::Error,
    io::Read,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    path::Path,
    sync::{Arc, Barrier},
    time::Instant,
};

use bytes::Bytes;
use quinn::rustls::{
    self, RootCertStore,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    task::JoinSet,
};

type Outcome<T = ()> = Result<T, Box<dyn Error + Send + Sync>>;

static BLOCK: [u8; 65536] = [7; 65536];

/// The clients of a crowd, and how many of them each thread connects at a time: together few enough for a server that
/// limits the handshakes of one address.
const THREADS: usize = 6;
const CLIENTS_PER_THREAD: usize = 50;
const CONNECTING: usize = 5;

/// The sending half of a stream. `shutdown` is no use, as in s2n-quic it waits for the peer.
trait Sender: AsyncWrite + Unpin {
    fn end(&mut self) -> Outcome;
    /// Writes without a copy.
    async fn give(&mut self, data: Bytes) -> Outcome;
}

/// The receiving half, for reads without a copy.
trait Receiver {
    async fn take(&mut self) -> Outcome<Option<Bytes>>;
}

impl Sender for quinn::SendStream {
    fn end(&mut self) -> Outcome {
        Ok(self.finish()?)
    }
    async fn give(&mut self, data: Bytes) -> Outcome {
        Ok(self.write_chunk(data).await?)
    }
}

impl Receiver for quinn::RecvStream {
    async fn take(&mut self) -> Outcome<Option<Bytes>> {
        Ok(self.read_chunk(usize::MAX, true).await?.map(|chunk| chunk.bytes))
    }
}

impl Sender for s2n_quic::stream::SendStream {
    fn end(&mut self) -> Outcome {
        Ok(self.finish()?)
    }
    async fn give(&mut self, data: Bytes) -> Outcome {
        Ok(self.send(data).await?)
    }
}

impl Receiver for s2n_quic::stream::ReceiveStream {
    async fn take(&mut self) -> Outcome<Option<Bytes>> {
        Ok(self.receive().await?)
    }
}

/// Opens a stream.
trait Open {
    async fn open(&mut self) -> Outcome<(impl Sender, impl AsyncRead + Unpin)>;
}

impl Open for quinn::Connection {
    async fn open(&mut self) -> Outcome<(impl Sender, impl AsyncRead + Unpin)> {
        Ok(self.open_bi().await?)
    }
}

impl Open for s2n_quic::Connection {
    async fn open(&mut self) -> Outcome<(impl Sender, impl AsyncRead + Unpin)> {
        let (recv, send) = self.open_bidirectional_stream().await?.split();
        Ok((send, recv))
    }
}

#[tokio::main]
async fn main() -> Outcome {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        ["quinn", task @ ("server" | "perf"), address, cert, key] => serve_quinn(address.parse()?, cert, key, task == "perf").await,
        ["s2n", task @ ("server" | "perf"), address, cert, key] => serve_s2n(address.parse()?, cert, key, task == "perf").await,
        ["quinn", "client", address, root, "crowd", count] => crowd(address.parse()?, root, count.parse()?),
        ["quinn", "client", address, root, task, count] => {
            let (endpoint, mut connection) = connect_quinn(address.parse()?, quinn_config(root)?).await?;
            run(&mut connection, task, count.parse()?).await?;
            connection.close(0u32.into(), b"done");
            endpoint.wait_idle().await;
            Ok(())
        }
        ["s2n", "client", address, root, task, count] => {
            let address = address.parse()?;
            let client = s2n_quic::Client::builder().with_tls(Path::new(root))?.with_io(any_port(address))?.start()?;
            let to = s2n_quic::client::Connect::new(address).with_server_name("localhost");
            let mut connection = client.connect(to).await?;
            run(&mut connection, task, count.parse()?).await?;
            connection.close(0u32.into());
            Ok(())
        }
        _ => Err("usage: speed-rust quinn|s2n server|perf ADDRESS CERT.PEM KEY.PEM | client ADDRESS ROOT.PEM download|upload|many|crowd COUNT".into()),
    }
}

/// quinn's own choice.
fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    #[allow(deprecated)]
    Arc::new(rustls::crypto::ring::default_provider())
}

/// Offers the protocol of the servers here, and s2n-quic's own.
fn quinn_config(root: &str) -> Outcome<quinn::ClientConfig> {
    let mut roots = RootCertStore::empty();
    roots.add(CertificateDer::from_pem_file(root)?)?;
    let mut tls = rustls::ClientConfig::builder_with_provider(provider())
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_root_certificates(roots)
        .with_no_client_auth();
    tls.alpn_protocols = vec![b"speed".to_vec(), b"h3".to_vec()];
    Ok(quinn::ClientConfig::new(Arc::new(quinn::crypto::rustls::QuicClientConfig::try_from(tls)?)))
}

/// Connects from a socket of its own.
async fn connect_quinn(address: SocketAddr, config: quinn::ClientConfig) -> Outcome<(quinn::Endpoint, quinn::Connection)> {
    let mut endpoint = quinn::Endpoint::client(any_port(address))?;
    endpoint.set_default_client_config(config);
    let connection = endpoint.connect(address, "localhost")?.await?;
    Ok((endpoint, connection))
}

/// Clients on `THREADS` threads, which share `count` echoes. Each sends its next when it has the last. Once all are
/// connected it says so and waits for a line. Then the clock runs until all are done, and they leave when the input ends.
fn crowd(address: SocketAddr, root: &str, count: u64) -> Outcome {
    let config = quinn_config(root)?;
    // For the threads and this one, which meet here when all are connected, to start, when all are done, and to leave.
    let step = &Barrier::new(THREADS + 1);
    std::thread::scope(|scope| {
        let threads: Vec<_> = (0..THREADS)
            .map(|_| {
                let config = config.clone();
                scope.spawn(move || {
                    // A runtime for all threads would have only one of them wait for sockets, which is too slow.
                    let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build();
                    let result = runtime.map_err(Into::into).and_then(|r| r.block_on(crowd_part(address, config, count, step)));
                    // The others would wait for ever.
                    result.unwrap_or_else(|error| {
                        eprintln!("{error}");
                        std::process::exit(1)
                    });
                })
            })
            .collect();
        step.wait();
        println!("connected");
        std::io::stdin().read_line(&mut String::new())?;
        let started = Instant::now();
        step.wait();
        step.wait();
        println!("{}", started.elapsed().as_micros());
        std::io::stdin().read_to_end(&mut Vec::new())?;
        step.wait();
        threads.into_iter().for_each(|t| t.join().expect("a client thread panicked"));
        Ok(())
    })
}

async fn crowd_part(address: SocketAddr, config: quinn::ClientConfig, count: u64, step: &Barrier) -> Outcome {
    let echo: Arc<[u8]> = [b"e", &BLOCK[..100]].concat().into();
    let mut clients = Vec::new();
    while clients.len() < CLIENTS_PER_THREAD {
        let connecting: Vec<_> = (0..CONNECTING).map(|_| tokio::spawn(connect_quinn(address, config.clone()))).collect();
        for client in connecting {
            let (endpoint, mut connection) = client.await??;
            request(&mut connection, &echo, 0, 101, &mut [0; 256]).await?;
            clients.push((endpoint, connection));
        }
    }
    let each = count / (THREADS * CLIENTS_PER_THREAD) as u64;
    step.wait();
    step.wait();
    let mut busy = JoinSet::new();
    for (_, connection) in &clients {
        let (mut connection, echo) = (connection.clone(), echo.clone());
        busy.spawn(async move {
            for _ in 0..each {
                request(&mut connection, &echo, 0, 101, &mut [0; 256]).await?;
            }
            Outcome::Ok(())
        });
    }
    while let Some(result) = busy.join_next().await {
        result??;
    }
    step.wait();
    step.wait();
    Ok(())
}

/// Where a client binds that has to reach `peer`, on this machine or another.
fn any_port(peer: SocketAddr) -> SocketAddr {
    let ip: IpAddr = if peer.is_ipv4() { Ipv4Addr::UNSPECIFIED.into() } else { Ipv6Addr::UNSPECIFIED.into() };
    (ip, 0).into()
}

async fn serve_quinn(address: SocketAddr, cert: &str, key: &str, perf: bool) -> Outcome {
    let mut tls = rustls::ServerConfig::builder_with_provider(provider())
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_no_client_auth()
        .with_single_cert(vec![CertificateDer::from_pem_file(cert)?], PrivateKeyDer::from_pem_file(key)?)?;
    tls.alpn_protocols = vec![if perf { b"perf".to_vec() } else { b"speed".to_vec() }];
    let crypto = quinn::crypto::rustls::QuicServerConfig::try_from(tls)?;
    let endpoint = quinn::Endpoint::server(quinn::ServerConfig::with_crypto(Arc::new(crypto)), address)?;
    println!("listening");
    while let Some(incoming) = endpoint.accept().await {
        tokio::spawn(async move {
            let connection = incoming.await?;
            loop {
                let (send, recv) = connection.accept_bi().await?;
                if perf {
                    tokio::spawn(respond(send, recv));
                } else {
                    tokio::spawn(work(send, recv));
                }
            }
            #[allow(unreachable_code)]
            Outcome::Ok(())
        });
    }
    Ok(())
}

async fn serve_s2n(address: SocketAddr, cert: &str, key: &str, perf: bool) -> Outcome {
    let tls = s2n_quic::provider::tls::default::Server::builder()
        .with_certificate(Path::new(cert), Path::new(key))?
        .with_application_protocols([if perf { "perf" } else { "h3" }].iter())?
        .build()?;
    let mut server = s2n_quic::Server::builder().with_tls(tls)?.with_io(address)?.start()?;
    println!("listening");
    while let Some(mut connection) = server.accept().await {
        tokio::spawn(async move {
            while let Ok(Some(stream)) = connection.accept_bidirectional_stream().await {
                let (recv, send) = stream.split();
                if perf {
                    tokio::spawn(respond(send, recv));
                } else {
                    tokio::spawn(work(send, recv));
                }
            }
        });
    }
    Ok(())
}

async fn work(mut send: impl Sender, mut recv: impl AsyncRead + Unpin) -> Outcome {
    let mut buffer = vec![0; BLOCK.len()];
    match recv.read_u8().await? {
        b'd' => {
            let size = recv.read_u64().await?;
            write(&mut send, size).await?;
        }
        b'u' => {
            let got = count(&mut recv, &mut buffer).await?;
            send.write_all(&got.to_be_bytes()).await?;
        }
        kind => {
            buffer[0] = kind;
            let mut kept = 1;
            loop {
                let len = recv.read(&mut buffer[kept..]).await?;
                send.write_all(&buffer[..kept + len]).await?;
                kept = 0;
                if len == 0 {
                    break;
                }
            }
        }
    }
    send.end()
}

/// The first 8 bytes say how much to send back, once the client has sent the rest.
async fn respond(mut send: impl Sender, mut recv: impl Receiver) -> Outcome {
    let (mut size, mut got) = ([0; 8], 0);
    while let Some(chunk) = recv.take().await? {
        let len = chunk.len().min(8 - got);
        size[got..got + len].copy_from_slice(&chunk[..len]);
        got += len;
    }
    let mut left = u64::from_be_bytes(size);
    while left > 0 {
        let len = left.min(BLOCK.len() as u64);
        send.give(Bytes::from_static(&BLOCK[..len as usize])).await?;
        left -= len;
    }
    send.end()
}

async fn write(send: &mut impl Sender, mut size: u64) -> Outcome {
    while size > 0 {
        let len = size.min(BLOCK.len() as u64);
        send.write_all(&BLOCK[..len as usize]).await?;
        size -= len;
    }
    Ok(())
}

async fn count(recv: &mut (impl AsyncRead + Unpin), buffer: &mut [u8]) -> Outcome<u64> {
    let mut got = 0;
    loop {
        match recv.read(buffer).await? {
            0 => return Ok(got),
            len => got += len as u64,
        }
    }
}

async fn run(connection: &mut impl Open, task: &str, size: u64) -> Outcome {
    let mut buffer = vec![0; BLOCK.len()];
    let echo = [b"e", &BLOCK[..100]].concat();
    request(connection, &echo, 0, 101, &mut buffer).await?;
    let started = Instant::now();
    match task {
        "download" => request(connection, &[b"d", &size.to_be_bytes()[..]].concat(), 0, size, &mut buffer).await?,
        "upload" => request(connection, b"u", size, 8, &mut buffer).await?,
        "many" => {
            for _ in 0..size {
                request(connection, &echo, 0, 101, &mut buffer).await?;
            }
        }
        _ => return Err("no such task".into()),
    }
    println!("{}", started.elapsed().as_micros());
    Ok(())
}

/// Sends `head` and `body` more bytes on a new stream, and counts what comes back.
async fn request(connection: &mut impl Open, head: &[u8], body: u64, reply: u64, buffer: &mut [u8]) -> Outcome {
    let (mut send, mut recv) = connection.open().await?;
    send.write_all(head).await?;
    write(&mut send, body).await?;
    send.end()?;
    let got = count(&mut recv, buffer).await?;
    if got == reply { Ok(()) } else { Err(format!("{got} bytes came, not {reply}").into()) }
}
