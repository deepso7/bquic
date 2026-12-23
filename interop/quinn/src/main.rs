//! Usage: `quinn-server ADDRESS CERT.PEM KEY.PEM`. Serves the tasks of `interop/client` on the streams of
//! each connection, and says how connections end.

use std::{error::Error, fs::File, io::BufReader, sync::Arc};

use quinn::{Connection, ConnectionError, Endpoint, RecvStream, SendStream, ServerConfig, crypto::rustls::QuicServerConfig, rustls};

type Outcome = Result<(), Box<dyn Error + Send + Sync>>;

#[tokio::main]
async fn main() -> Outcome {
    let [address, cert, key] = std::env::args().skip(1).collect::<Vec<_>>().try_into().map_err(|_| "usage: quinn-server ADDRESS CERT.PEM KEY.PEM")?;
    let chain = rustls_pemfile::certs(&mut BufReader::new(File::open(cert)?)).collect::<Result<_, _>>()?;
    let key = rustls_pemfile::private_key(&mut BufReader::new(File::open(key)?))?.ok_or("no key")?;
    // Deprecated for lack of post-quantum algorithms, but the other provider needs more to build.
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut tls = rustls::ServerConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_no_client_auth()
        .with_single_cert(chain, key)?;
    tls.alpn_protocols = vec![b"echo".to_vec()];
    let endpoint = Endpoint::server(ServerConfig::with_crypto(Arc::new(QuicServerConfig::try_from(tls)?)), address.parse()?)?;
    println!("listening");
    while let Some(incoming) = endpoint.accept().await {
        tokio::spawn(async move {
            if let Ok(connection) = incoming.await {
                serve(connection).await;
            }
        });
    }
    Ok(())
}

async fn serve(connection: Connection) {
    loop {
        match connection.accept_bi().await {
            Ok((send, recv)) => drop(tokio::spawn(work(send, recv))),
            Err(ConnectionError::ApplicationClosed(close)) => {
                return println!("closed: code {}, {}", close.error_code, String::from_utf8_lossy(&close.reason));
            }
            Err(error) => return println!("ended: {error}"),
        }
    }
}

fn pattern(i: usize) -> u8 {
    (i ^ i >> 8 ^ i >> 16) as u8
}

async fn work(mut send: SendStream, mut recv: RecvStream) -> Outcome {
    let mut kind = [0];
    recv.read_exact(&mut kind).await?;
    let mut buffer = vec![0; 65536];
    match kind[0] {
        // It reads no more until all it read was taken, so a client that only writes gets stuck.
        b'e' => {
            send.write_all(&kind).await?;
            while let Some(len) = recv.read(&mut buffer).await? {
                send.write_all(&buffer[..len]).await?;
            }
        }
        b'd' => {
            let mut size = [0; 8];
            recv.read_exact(&mut size).await?;
            let size = u64::from_be_bytes(size) as usize;
            for start in (0..size).step_by(buffer.len()) {
                let len = buffer.len().min(size - start);
                for (i, byte) in buffer[..len].iter_mut().enumerate() {
                    *byte = pattern(start + i);
                }
                send.write_all(&buffer[..len]).await?;
            }
        }
        _ => {
            let (mut got, mut right) = (0, 0u64);
            while let Some(len) = recv.read(&mut buffer).await? {
                right += buffer[..len].iter().enumerate().filter(|(i, byte)| **byte == pattern(got + i)).count() as u64;
                got += len;
            }
            send.write_all(&right.to_be_bytes()).await?;
        }
    }
    send.finish()?;
    Ok(())
}
