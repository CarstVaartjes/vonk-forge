//! Token and literal helpers for the bound types `bounds` writes.
use proc_macro2::TokenStream;
use quote::{ToTokens, quote};
use serde_json::Value;

/// A type path as attribute text: no token spacing except after commas.
pub(super) fn compact(tokens: &TokenStream) -> String {
    tokens.to_string().replace(' ', "").replace(',', ", ")
}

pub(super) fn type_text(ty: &syn::Type) -> String {
    ty.to_token_stream()
        .to_string()
        .replace(' ', "")
        .replace("self::", "")
}

/// The single generic argument of `ty` when its path (without arguments) is `path`.
pub(super) fn argument<'t>(ty: &'t syn::Type, path: &str) -> Option<&'t syn::Type> {
    let syn::Type::Path(type_path) = ty else {
        return None;
    };
    let segments: Vec<_> = type_path
        .path
        .segments
        .iter()
        .map(|segment| segment.ident.to_string())
        .collect();
    let expected: Vec<_> = path.trim_start_matches("::").split("::").collect();
    if segments != expected {
        return None;
    }
    let syn::PathArguments::AngleBracketed(arguments) = &type_path.path.segments.last()?.arguments
    else {
        return None;
    };
    arguments.args.iter().rev().find_map(|argument| {
        if let syn::GenericArgument::Type(ty) = argument {
            Some(ty)
        } else {
            None
        }
    })
}

pub(super) fn integer_bound(value: &Value, at: &str) -> Result<i128, String> {
    if let Some(value) = value.as_i64() {
        return Ok(i128::from(value));
    }
    if let Some(value) = value.as_u64() {
        return Ok(i128::from(value));
    }
    match value.as_f64() {
        #[expect(
            clippy::cast_possible_truncation,
            reason = "checked integral and small just before"
        )]
        Some(value) if value.fract() == 0.0 && value.abs() < 1e18 => Ok(value as i128),
        _ => Err(format!("{at}: bound {value} is not an integer")),
    }
}

pub(super) fn literal(value: i128) -> TokenStream {
    match value {
        i128::MIN => quote!({ i128::MIN }),
        i128::MAX => quote!({ i128::MAX }),
        value => {
            let literal = proc_macro2::Literal::i128_unsuffixed(value);
            if value < 0 {
                quote!({ #literal })
            } else {
                quote!(#literal)
            }
        }
    }
}

pub(super) fn usize_literal(
    value: Option<&Value>,
    default: usize,
    at: &str,
) -> Result<TokenStream, String> {
    match value {
        None if default == usize::MAX => Ok(quote!({ usize::MAX })),
        None => Ok(proc_macro2::Literal::usize_unsuffixed(default).into_token_stream()),
        Some(value) => value
            .as_u64()
            .and_then(|value| usize::try_from(value).ok())
            .map(|value| proc_macro2::Literal::usize_unsuffixed(value).into_token_stream())
            .ok_or(format!("{at}: length bound {value} is not a count")),
    }
}
