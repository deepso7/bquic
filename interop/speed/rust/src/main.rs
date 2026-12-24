//! Usage: `speed-rust quinn|s2n server ADDRESS CERT.PEM KEY.PEM`, or `speed-rust quinn|s2n client ADDRESS
//! ROOT.PEM TASK COUNT`. `interop/speed/README.md` has the tasks. Both libraries share the code that does them.

use std::{
    error::Error,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    path::Path,
    sync::Arc,
    time::Instant,
};

use quinn::rustls::{
    RootCertStore,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

type Outcome<T = ()> = Result<T, Box<dyn Error + Send + Sync>>;

static BLOCK: [u8; 65536] = [7; 65536];

/// The sending half of a stream. `shutdown` is no use, as in s2n-quic it waits for the peer.
trait Sender: AsyncWrite + Unpin {
    fn end(&mut self) -> Outcome;
}

impl Sender for quinn::SendStream {
    fn end(&mut self) -> Outcome {
        Ok(self.finish()?)
    }
}

impl Sender for s2n_quic::stream::SendStream {
    fn end(&mut self) -> Outcome {
        Ok(self.finish()?)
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
        ["quinn", "server", address, cert, key] => serve_quinn(address.parse()?, cert, key).await,
        ["s2n", "server", address, cert, key] => serve_s2n(address.parse()?, cert, key).await,
        ["quinn", "client", address, root, task, count] => {
            let mut roots = RootCertStore::empty();
            roots.add(CertificateDer::from_pem_file(root)?)?;
            let address = address.parse()?;
            let mut endpoint = quinn::Endpoint::client(any_port(address))?;
            endpoint.set_default_client_config(quinn::ClientConfig::with_root_certificates(Arc::new(roots))?);
            let mut connection = endpoint.connect(address, "localhost")?.await?;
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
        _ => Err("usage: speed-rust quinn|s2n server ADDRESS CERT.PEM KEY.PEM | client ADDRESS ROOT.PEM download|upload|many COUNT".into()),
    }
}

/// Where a client binds that has to reach `peer`, on this machine or another.
fn any_port(peer: SocketAddr) -> SocketAddr {
    let ip: IpAddr = if peer.is_ipv4() { Ipv4Addr::UNSPECIFIED.into() } else { Ipv6Addr::UNSPECIFIED.into() };
    (ip, 0).into()
}

async fn serve_quinn(address: SocketAddr, cert: &str, key: &str) -> Outcome {
    let config = quinn::ServerConfig::with_single_cert(vec![CertificateDer::from_pem_file(cert)?], PrivateKeyDer::from_pem_file(key)?)?;
    let endpoint = quinn::Endpoint::server(config, address)?;
    println!("listening");
    while let Some(incoming) = endpoint.accept().await {
        tokio::spawn(async move {
            let connection = incoming.await?;
            loop {
                let (send, recv) = connection.accept_bi().await?;
                tokio::spawn(work(send, recv));
            }
            #[allow(unreachable_code)]
            Outcome::Ok(())
        });
    }
    Ok(())
}

async fn serve_s2n(address: SocketAddr, cert: &str, key: &str) -> Outcome {
    let mut server = s2n_quic::Server::builder().with_tls((Path::new(cert), Path::new(key)))?.with_io(address)?.start()?;
    println!("listening");
    while let Some(mut connection) = server.accept().await {
        tokio::spawn(async move {
            while let Ok(Some(stream)) = connection.accept_bidirectional_stream().await {
                let (recv, send) = stream.split();
                tokio::spawn(work(send, recv));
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
