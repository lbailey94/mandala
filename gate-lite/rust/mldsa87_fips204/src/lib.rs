//! Minimal offline C-ABI bridge for NIST FIPS 204 ML-DSA-87 via `fips204 = "0.5.0"`.

use core::slice;
use fips204::ml_dsa_87;
use fips204::traits::{KeyGen, SerDes, Signer, Verifier};

const PK_LEN: usize = ml_dsa_87::PK_LEN;
const SK_LEN: usize = ml_dsa_87::SK_LEN;
const SIG_LEN: usize = ml_dsa_87::SIG_LEN;
const SEED_LEN: usize = 32;

const _: () = assert!(PK_LEN == 2592);
const _: () = assert!(SK_LEN == 4896);
const _: () = assert!(SIG_LEN == 4627);

#[no_mangle]
pub extern "C" fn gate_lite_mldsa87_keygen(pk_out: *mut u8, sk_out: *mut u8) -> i32 {
    if pk_out.is_null() || sk_out.is_null() {
        return -1;
    }
    let Ok((pk, sk)) = ml_dsa_87::try_keygen() else {
        return -2;
    };
    let pk_bytes = pk.into_bytes();
    let sk_bytes = sk.into_bytes();
    unsafe {
        core::ptr::copy_nonoverlapping(pk_bytes.as_ptr(), pk_out, PK_LEN);
        core::ptr::copy_nonoverlapping(sk_bytes.as_ptr(), sk_out, SK_LEN);
    }
    0
}

#[no_mangle]
pub extern "C" fn gate_lite_mldsa87_keygen_from_seed(
    seed_ptr: *const u8,
    seed_len: usize,
    pk_out: *mut u8,
    sk_out: *mut u8,
) -> i32 {
    if seed_ptr.is_null() || pk_out.is_null() || sk_out.is_null() || seed_len != SEED_LEN {
        return -1;
    }
    let seed_slice = unsafe { slice::from_raw_parts(seed_ptr, seed_len) };
    let Ok(seed_arr) = <[u8; SEED_LEN]>::try_from(seed_slice) else {
        return -1;
    };
    let (pk, sk) = ml_dsa_87::KG::keygen_from_seed(&seed_arr);
    let pk_bytes = pk.into_bytes();
    let sk_bytes = sk.into_bytes();
    unsafe {
        core::ptr::copy_nonoverlapping(pk_bytes.as_ptr(), pk_out, PK_LEN);
        core::ptr::copy_nonoverlapping(sk_bytes.as_ptr(), sk_out, SK_LEN);
    }
    0
}

#[no_mangle]
pub extern "C" fn gate_lite_mldsa87_sign_with_sk(
    sk_ptr: *const u8,
    sk_len: usize,
    msg_ptr: *const u8,
    msg_len: usize,
    sig_out: *mut u8,
) -> i32 {
    if sk_ptr.is_null() || sig_out.is_null() || sk_len != SK_LEN {
        return -1;
    }
    if msg_len > 0 && msg_ptr.is_null() {
        return -1;
    }
    let sk_slice = unsafe { slice::from_raw_parts(sk_ptr, sk_len) };
    let Ok(sk_arr) = <[u8; SK_LEN]>::try_from(sk_slice) else {
        return -1;
    };
    let Ok(sk) = ml_dsa_87::PrivateKey::try_from_bytes(sk_arr) else {
        return -2;
    };
    let msg_slice = if msg_len == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(msg_ptr, msg_len) }
    };
    let Ok(sig) = sk.try_sign(msg_slice, &[]) else {
        return -3;
    };
    unsafe {
        core::ptr::copy_nonoverlapping(sig.as_ptr(), sig_out, SIG_LEN);
    }
    0
}

#[no_mangle]
pub extern "C" fn gate_lite_mldsa87_sign_with_seed(
    seed_ptr: *const u8,
    seed_len: usize,
    msg_ptr: *const u8,
    msg_len: usize,
    sig_out: *mut u8,
) -> i32 {
    if seed_ptr.is_null() || sig_out.is_null() || seed_len != SEED_LEN {
        return -1;
    }
    if msg_len > 0 && msg_ptr.is_null() {
        return -1;
    }
    let seed_slice = unsafe { slice::from_raw_parts(seed_ptr, seed_len) };
    let Ok(seed_arr) = <[u8; SEED_LEN]>::try_from(seed_slice) else {
        return -1;
    };
    let (_, sk) = ml_dsa_87::KG::keygen_from_seed(&seed_arr);
    let msg_slice = if msg_len == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(msg_ptr, msg_len) }
    };
    let Ok(sig) = sk.try_sign(msg_slice, &[]) else {
        return -3;
    };
    unsafe {
        core::ptr::copy_nonoverlapping(sig.as_ptr(), sig_out, SIG_LEN);
    }
    0
}

#[no_mangle]
pub extern "C" fn gate_lite_mldsa87_verify(
    pk_ptr: *const u8,
    pk_len: usize,
    msg_ptr: *const u8,
    msg_len: usize,
    sig_ptr: *const u8,
    sig_len: usize,
) -> i32 {
    if pk_ptr.is_null() || sig_ptr.is_null() || pk_len != PK_LEN || sig_len != SIG_LEN {
        return 0;
    }
    if msg_len > 0 && msg_ptr.is_null() {
        return 0;
    }
    let pk_slice = unsafe { slice::from_raw_parts(pk_ptr, pk_len) };
    let sig_slice = unsafe { slice::from_raw_parts(sig_ptr, sig_len) };
    let Ok(pk_arr) = <[u8; PK_LEN]>::try_from(pk_slice) else {
        return 0;
    };
    let Ok(sig_arr) = <[u8; SIG_LEN]>::try_from(sig_slice) else {
        return 0;
    };
    let Ok(pk) = ml_dsa_87::PublicKey::try_from_bytes(pk_arr) else {
        return 0;
    };
    let msg_slice = if msg_len == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(msg_ptr, msg_len) }
    };
    if pk.verify(msg_slice, &sig_arr, &[]) {
        1
    } else {
        0
    }
}
