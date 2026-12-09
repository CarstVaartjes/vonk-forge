//! Text bound types, scalar union members and the names generated rules take.
use super::tokens::{type_text, usize_literal};
use super::{Bounds, NAMED_TEXT, unhandled};
use proc_macro2::TokenStream;
use quote::{format_ident, quote};
use serde_json::Value;

pub(super) fn pascal(text: &str) -> String {
    text.split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|part| !part.is_empty())
        .map(|part| {
            let mut chars = part.chars();
            chars.next().map_or_else(String::new, |first| {
                first.to_ascii_uppercase().to_string() + chars.as_str()
            })
        })
        .collect()
}

pub(super) fn snake(text: &str) -> String {
    let mut out = String::new();
    for (index, c) in text.chars().enumerate() {
        if c.is_ascii_uppercase() {
            if index > 0 {
                out.push('_');
            }
            out.push(c.to_ascii_lowercase());
        } else if c.is_ascii_alphanumeric() {
            out.push(c);
        } else {
            out.push('_');
        }
    }
    out
}

impl Bounds<'_> {
    pub(super) fn text(
        &mut self,
        schema: &Value,
        at: &str,
        owner: &str,
    ) -> Result<Option<TokenStream>, String> {
        unhandled(
            schema,
            &["pattern", "minLength", "maxLength", "const", "format"],
            at,
        )?;
        let pattern = schema.get("pattern").and_then(Value::as_str);
        let constant = schema.get("const").and_then(Value::as_str);
        let datetime = match schema.get("format").and_then(Value::as_str) {
            None => false,
            Some("date-time") => true,
            Some(other) => return Err(format!("{at}: text format {other} has no bound type")),
        };
        if schema.get("const").is_some() && constant.is_none() {
            return Err(format!("{at}: a text constant must be a string"));
        }
        if pattern.is_none()
            && constant.is_none()
            && !datetime
            && schema.get("minLength").is_none()
            && schema.get("maxLength").is_none()
        {
            return Ok(None);
        }
        let named = NAMED_TEXT
            .iter()
            .find(|(source, _)| Some(*source) == pattern)
            .map(|(_, name)| format_ident!("{name}"));
        let rule = match (named, constant, datetime) {
            (Some(named), None, false) => quote!(wire::#named),
            (None, None, false) if pattern.is_none() => quote!(wire::AnyText),
            _ => {
                let key = format!("{pattern:?}|{constant:?}|{datetime}");
                let name = format_ident!("{owner}Rule");
                let mut checks = Vec::new();
                if let Some(pattern) = pattern {
                    let translated = jsonschema_regex::to_rust_regex(pattern)
                        .map_err(|()| format!("{at}: pattern {pattern} cannot be translated"))?;
                    let translated = translated.as_ref();
                    fancy_regex::Regex::new(translated).map_err(|error| {
                        format!("{at}: pattern {pattern} does not compile: {error}")
                    })?;
                    checks.push(quote! {{
                        static PATTERN: wire::Pattern =
                            wire::Pattern::new(#translated);
                        PATTERN.matches(value)
                    }});
                }
                if let Some(constant) = constant {
                    checks.push(quote!(value == #constant));
                }
                if datetime {
                    checks.push(quote!(crate::wire_datetime::is_rfc3339(value)));
                }
                let entry = self
                    .rules
                    .entry(key)
                    .or_insert_with(|| (name, quote!(#(#checks)&&*)));
                let name = &entry.0;
                quote!(#name)
            }
        };
        let minimum = usize_literal(schema.get("minLength"), 0, at)?;
        let maximum = usize_literal(schema.get("maxLength"), usize::MAX, at)?;
        Ok(Some(quote!(wire::Text<#rule, #minimum, #maximum>)))
    }

    /// The bounded decode type for one scalar member of an anonymous union.
    pub(crate) fn member(
        &mut self,
        union: &Value,
        payload: &syn::Type,
        owner: &str,
    ) -> Result<Option<TokenStream>, String> {
        let kind = match type_text(payload).as_str() {
            "::std::string::String" => "string",
            "bool" => "boolean",
            "f64" => "number",
            "u8" | "u16" | "u32" | "u64" | "i64" | "Integer" | "crate::integer::Integer" => {
                "integer"
            }
            _ => return Ok(None),
        };
        let branches: Vec<&Value> = ["anyOf", "oneOf"]
            .iter()
            .filter_map(|key| union.get(*key).and_then(Value::as_array))
            .flatten()
            .filter(|branch| self.resolve(branch).get("type") == Some(&Value::from(kind)))
            .collect();
        match branches.as_slice() {
            [branch] => {
                let branch = (*branch).clone();
                self.mirror(payload, &branch, &format!("{owner} {kind} member"), owner)
            }
            _ => Err(format!("{owner}: {kind} member is not one union branch")),
        }
    }
}
