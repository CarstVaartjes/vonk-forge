use proc_macro2::TokenStream;
use quote::{format_ident, quote};
use syn::{Item, parse_quote};

// Serde's derived untagged enum buffers Content, which cannot represent
// arbitrary-precision integers or preserve RawValue through nested models.
// Try the generated payload types in order from the original-kind Value
// instead; each named payload refuses what its own contract refuses, and a
// bounded scalar member decodes through its bound (`members`, by variant).
pub(super) fn untagged_deserialize_impl(
    item: &mut syn::ItemEnum,
    members: &[Option<TokenStream>],
) -> Item {
    let ident = &item.ident;
    let (helpers, branches): (Vec<_>, Vec<_>) = item.variants.iter().zip(members).map(|(variant, member)| {
        let name = &variant.ident;
        match &variant.fields {
            syn::Fields::Unit => (quote! {}, quote! {
                if ::serde_json::from_value::<()>(value.clone()).is_ok() {
                    return Ok(Self::#name);
                }
            }),
            syn::Fields::Unnamed(fields) if fields.unnamed.len() == 1 => {
                let payload = &fields.unnamed.first().unwrap().ty;
                match member {
                    Some(bound) => (quote! {}, quote! {
                        if let Ok(payload) = ::serde_json::from_value::<#bound>(value.clone()) {
                            return Ok(Self::#name(crate::wire_check::Wire::into_value(payload)));
                        }
                    }),
                    None => (quote! {}, quote! {
                        if let Ok(payload) = ::serde_json::from_value::<#payload>(value.clone()) {
                            return Ok(Self::#name(payload));
                        }
                    }),
                }
            }
            syn::Fields::Unnamed(fields) => {
                let types: Vec<_> = fields.unnamed.iter().map(|field| &field.ty).collect();
                let names: Vec<_> = (0..types.len()).map(|index| format_ident!("value{index}")).collect();
                (quote! {}, quote! {
                    if let Ok((#(#names),*)) = ::serde_json::from_value::<(#(#types),*)>(value.clone()) {
                        return Ok(Self::#name(#(#names),*));
                    }
                })
            }
            syn::Fields::Named(fields) => {
                let helper = format_ident!("Raw{name}");
                let names: Vec<_> = fields.named.iter().map(|field| field.ident.as_ref().unwrap()).collect();
                (quote! {
                    #[derive(::serde::Deserialize)]
                    struct #helper #fields
                }, quote! {
                    if let Ok(payload) = ::serde_json::from_value::<#helper>(value.clone()) {
                        return Ok(Self::#name { #(#names: payload.#names),* });
                    }
                })
            }
        }
    }).unzip();
    let implementation = parse_quote! {
        impl<'de> ::serde::Deserialize<'de> for #ident {
            fn deserialize<D: ::serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
                #(#helpers)*
                let value = crate::wire_check::original_value(deserializer)?;
                #(#branches)*
                Err(::serde::de::Error::custom(concat!("invalid canonical union ", stringify!(#ident))))
            }
        }
    };
    for attr in item
        .attrs
        .iter_mut()
        .filter(|attr| attr.path().is_ident("derive"))
    {
        let paths = attr
            .parse_args_with(
                syn::punctuated::Punctuated::<syn::Path, syn::Token![,]>::parse_terminated,
            )
            .unwrap();
        let retained: Vec<_> = paths
            .into_iter()
            .filter(|path| path.segments.last().unwrap().ident != "Deserialize")
            .collect();
        *attr = parse_quote!(#[derive(#(#retained),*)]);
    }
    implementation
}

/// A model decodes only from a JSON object and a word set only from a JSON
/// string: serde's derive alone also reads a struct from an array and a unit
/// variant from `{"word": null}`. A private `Raw` keeps the derived field
/// decoding (bounds, defaults, unknown-member refusal) behind that gate.
#[expect(
    clippy::wildcard_enum_match_arm,
    reason = "syn::Item is non_exhaustive: other items keep their declarations"
)]
pub(super) fn gated_deserialize_impl(item: &mut Item) -> Result<Option<Item>, String> {
    let (ident, attrs, fields_or_variants, gate, construction) = match item {
        Item::Struct(item) => {
            let syn::Fields::Named(fields) = &item.fields else {
                return Ok(None);
            };
            let names: Vec<_> = fields
                .named
                .iter()
                .map(|f| f.ident.clone().unwrap())
                .collect();
            let binding = if names.is_empty() {
                quote!(_raw)
            } else {
                quote!(raw)
            };
            (
                item.ident.clone(),
                &mut item.attrs,
                quote!(struct Raw #fields),
                quote!(let #binding: Raw = crate::wire_check::object(deserializer)?;),
                quote! { Self { #(#names: raw.#names),* } },
            )
        }
        Item::Enum(item) => {
            if item
                .variants
                .iter()
                .any(|variant| !matches!(variant.fields, syn::Fields::Unit))
            {
                return Err(format!(
                    "{}: a tagged enum with data has no wire gate",
                    item.ident
                ));
            }
            let variants = &item.variants;
            let names: Vec<_> = item.variants.iter().map(|variant| &variant.ident).collect();
            (
                item.ident.clone(),
                &mut item.attrs,
                quote!(enum Raw { #variants }),
                quote!(let raw: Raw = crate::wire_check::word(deserializer)?;),
                quote! { match raw { #(Raw::#names => Self::#names),* } },
            )
        }
        _ => return Ok(None),
    };
    let derives_deserialize = attrs.iter().any(|attr| {
        attr.path().is_ident("derive")
            && attr
                .parse_args_with(
                    syn::punctuated::Punctuated::<syn::Path, syn::Token![,]>::parse_terminated,
                )
                .unwrap()
                .iter()
                .any(|path| path.segments.last().unwrap().ident == "Deserialize")
    });
    if !derives_deserialize {
        return Ok(None);
    }
    let serde_attrs: Vec<_> = attrs
        .iter()
        .filter(|attr| attr.path().is_ident("serde"))
        .cloned()
        .collect();
    for attr in attrs
        .iter_mut()
        .filter(|attr| attr.path().is_ident("derive"))
    {
        let paths = attr
            .parse_args_with(
                syn::punctuated::Punctuated::<syn::Path, syn::Token![,]>::parse_terminated,
            )
            .unwrap();
        let retained: Vec<_> = paths
            .into_iter()
            .filter(|path| path.segments.last().unwrap().ident != "Deserialize")
            .collect();
        *attr = parse_quote!(#[derive(#(#retained),*)]);
    }
    Ok(Some(parse_quote! {
        impl<'de> ::serde::Deserialize<'de> for #ident {
            fn deserialize<D: ::serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
                #[derive(::serde::Deserialize)]
                #(#serde_attrs)*
                #fields_or_variants
                #gate
                Ok(#construction)
            }
        }
    }))
}
