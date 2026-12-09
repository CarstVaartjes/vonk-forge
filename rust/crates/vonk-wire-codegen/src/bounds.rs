//! Contract constraints as Rust types the deserializer enforces.
//!
//! typify declares the field types; this pass reads each field's exported
//! schema and gives a constrained field a bounded decode type
//! (`vonk_agent_protocol::wire_check`) and an omitted field its contract
//! default. (typify already requires the key of a required nullable field.) A constraint it
//! cannot place is an error, so no Pydantic rule silently disappears.
use proc_macro2::TokenStream;
use quote::{ToTokens, format_ident, quote};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use syn::{Item, parse_quote};

mod text;
mod tokens;

use text::{pascal, snake};
use tokens::{argument, compact, integer_bound, literal, type_text, usize_literal};

/// Value constraints a bound type must consume: the validated keywords and
/// `const`; everything else is shape, annotation or an exporter extension.
fn constraints() -> impl Iterator<Item = &'static str> {
    crate::keywords::VALIDATED.iter().copied().chain(["const"])
}

/// Patterns with a named rule in `wire_check`.
const NAMED_TEXT: &[(&str, &str)] = &[
    ("^[0-9a-f]{64}$", "Sha256Hex"),
    ("^sha256:[0-9a-f]{64}$", "OciDigest"),
    ("^spk_[0-9a-f]{32}$", "NodeId"),
];
const UUID: &str = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$";
const UUID_V4: &str = "^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$";

pub(super) struct Bounds<'a> {
    defs: &'a Map<String, Value>,
    /// Generated type name -> schema name.
    names: &'a BTreeMap<String, String>,
    /// Rust names of every generated type.
    generated: BTreeSet<String>,
    /// Text rules by content, with the name of their first user.
    rules: BTreeMap<String, (syn::Ident, TokenStream)>,
    /// Default functions, in field order.
    defaults: Vec<Item>,
    default_names: Vec<syn::Ident>,
    /// The schema of each anonymous union enum, found at its field.
    pub(super) unions: BTreeMap<String, Value>,
}

fn has_constraint(schema: &Value) -> bool {
    match schema {
        Value::Object(object) => {
            constraints().any(|key| {
                object.contains_key(key)
                    && !(key == "const" && object.contains_key("x-vonk-typed-tag"))
            }) || object
                .iter()
                .filter(|(key, _)| !["default", "const", "enum"].contains(&key.as_str()))
                .any(|(_, child)| has_constraint(child))
        }
        Value::Array(values) => values.iter().any(has_constraint),
        Value::Null | Value::Bool(_) | Value::Number(_) | Value::String(_) => false,
    }
}

/// The keys of `schema` that constrain values, besides those `handled`.
fn unhandled(schema: &Value, handled: &[&str], at: &str) -> Result<(), String> {
    match constraints().find(|key| schema.get(*key).is_some() && !handled.contains(key)) {
        Some(key) => Err(format!(
            "{at}/{key}: no bound type carries this constraint here"
        )),
        None => Ok(()),
    }
}

impl<'a> Bounds<'a> {
    pub(super) fn new(
        defs: &'a Map<String, Value>,
        names: &'a BTreeMap<String, String>,
        items: &[Item],
    ) -> Self {
        let generated = items
            .iter()
            .filter_map(|item| {
                if let Item::Struct(item) = item {
                    Some(item.ident.to_string())
                } else if let Item::Enum(item) = item {
                    Some(item.ident.to_string())
                } else {
                    None
                }
            })
            .collect();
        Self {
            defs,
            names,
            generated,
            rules: BTreeMap::new(),
            defaults: Vec::new(),
            default_names: Vec::new(),
            unions: BTreeMap::new(),
        }
    }

    fn resolve<'s>(&'s self, schema: &'s Value) -> &'s Value {
        let mut schema = schema;
        while let Some(reference) = schema.get("$ref").and_then(Value::as_str) {
            let Some(target) = reference
                .strip_prefix("#/$defs/")
                .and_then(|name| self.defs.get(name))
            else {
                break;
            };
            schema = target;
        }
        schema
    }

    /// Add the bound, presence and default attributes to one generated struct.
    pub(super) fn apply(&mut self, item: &mut syn::ItemStruct) -> Result<(), String> {
        let name = item.ident.to_string();
        let Some(schema_name) = self.names.get(&name) else {
            return Ok(());
        };
        let definition = &self.defs[schema_name];
        let required: BTreeSet<&str> = definition
            .get("required")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .collect();
        let properties = definition
            .get("properties")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        for field in &mut item.fields {
            let ident = field.ident.as_ref().ok_or("tuple struct model")?;
            let mut property = ident.to_string().trim_start_matches("r#").to_owned();
            for attr in &field.attrs {
                if attr.path().is_ident("serde") {
                    attr.parse_nested_meta(|meta| {
                        if meta.path.is_ident("rename") {
                            property = meta.value()?.parse::<syn::LitStr>()?.value();
                        } else if meta.input.peek(syn::Token![=]) {
                            let _: syn::Expr = meta.value()?.parse()?;
                        }
                        Ok(())
                    })
                    .map_err(|error| format!("{ident}: serde attribute: {error}"))?;
                }
            }
            let at = format!("#/$defs/{schema_name}/properties/{property}");
            let schema = properties
                .get(&property)
                .ok_or(format!("{at}: generated field has no property"))?;
            let is_required = required.contains(property.as_str());
            let datetime = type_text(&field.ty).contains("DateTime");
            let mirror = if datetime {
                // `wire_datetime` decodes these; nothing else may constrain them.
                unhandled(self.resolve(schema), &["format"], &at)?;
                None
            } else {
                self.mirror(
                    &field.ty,
                    schema,
                    &at,
                    &format!("{name}{}", pascal(&property)),
                )?
            };
            if let Some(mirror) = mirror {
                // typify marks a required nullable field with a presence-only
                // `Option::deserialize`; the bound decoder also requires presence.
                field.attrs.retain(|attr| {
                    !attr.path().is_ident("serde")
                        || !attr
                            .to_token_stream()
                            .to_string()
                            .contains("deserialize_with = \"::std::option::Option::deserialize\"")
                });
                let path = compact(&quote!(wire::decode::<_, #mirror>));
                field
                    .attrs
                    .push(parse_quote!(#[serde(deserialize_with = #path)]));
            }
            if is_required {
                continue;
            }
            match schema.get("default") {
                None => return Err(format!("{at}: an optional field needs a contract default")),
                Some(Value::Null) => field.attrs.push(parse_quote!(#[serde(default)])),
                Some(default) => {
                    let function = format_ident!("default_{}_{}", snake(&name), snake(&property));
                    let ty = &field.ty;
                    let json = serde_json::to_string(default).map_err(|error| error.to_string())?;
                    self.defaults.push(parse_quote! {
                        pub(crate) fn #function() -> #ty {
                            wire::default_value(#json)
                        }
                    });
                    self.default_names.push(function.clone());
                    let path = function.to_string();
                    field.attrs.push(parse_quote!(#[serde(default = #path)]));
                }
            }
        }
        Ok(())
    }

    /// The bounded decode type for `ty` under `schema`, or `None` when the
    /// type alone (or its own deserializer) already enforces the contract.
    fn mirror(
        &mut self,
        ty: &syn::Type,
        schema: &Value,
        at: &str,
        owner: &str,
    ) -> Result<Option<TokenStream>, String> {
        if let Some(inner) = argument(ty, "::std::option::Option") {
            let schema = match schema.get("anyOf").and_then(Value::as_array) {
                Some(branches)
                    if branches
                        .iter()
                        .any(|b| b.get("type") == Some(&Value::from("null"))) =>
                {
                    let rest: Vec<_> = branches
                        .iter()
                        .filter(|b| b.get("type") != Some(&Value::from("null")))
                        .cloned()
                        .collect();
                    if let [single] = rest.as_slice() {
                        // A constraint beside `anyOf` (`format` on an optional
                        // date-time) binds the one non-null branch.
                        let mut single = single.clone();
                        for key in constraints() {
                            if let (Some(value), Some(branch)) =
                                (schema.get(key), single.as_object_mut())
                            {
                                branch.insert(key.to_owned(), value.clone());
                            }
                        }
                        single
                    } else {
                        unhandled(schema, &[], at)?;
                        serde_json::json!({"anyOf": rest})
                    }
                }
                _ => schema.clone(),
            };
            return Ok(self
                .mirror(inner, &schema, at, owner)?
                .map(|mirror| quote!(::std::option::Option<#mirror>)));
        }
        let text = type_text(ty);
        if let Some(name) = self.generated.get(&text).cloned() {
            if ["anyOf", "oneOf", "$ref"]
                .iter()
                .any(|key| schema.get(*key).is_some())
            {
                // The referenced or member types check their own values; a
                // constraint written beside them has nothing to bind to.
                unhandled(schema, &[], at)?;
            }
            let resolved = self.resolve(schema);
            let is_union = ["anyOf", "oneOf"]
                .iter()
                .any(|key| resolved.get(*key).is_some());
            if !self.names.contains_key(&name) && is_union {
                self.unions.insert(name, resolved.clone());
                return Ok(None);
            }
            if schema.get("$ref").is_none() && !is_union {
                // An anonymous enum (string words, a typed tag, integer words)
                // checks its own values.
                unhandled(schema, &["const"], at)?;
            }
            return Ok(None);
        }
        if let Some(inner) = argument(ty, "::std::vec::Vec") {
            let schema = self.resolve(schema).clone();
            unhandled(&schema, &["minItems", "maxItems"], at)?;
            let items = schema.get("items").cloned().unwrap_or(Value::Bool(true));
            let item = self.mirror(inner, &items, &format!("{at}/items"), owner)?;
            if schema.get("minItems").is_none() && schema.get("maxItems").is_none() {
                return Ok(item.map(|item| quote!(::std::vec::Vec<#item>)));
            }
            let item = item.unwrap_or_else(|| quote!(wire::Plain<#inner>));
            let minimum = usize_literal(schema.get("minItems"), 0, at)?;
            let maximum = usize_literal(schema.get("maxItems"), usize::MAX, at)?;
            return Ok(Some(quote!(wire::Items<#item, #minimum, #maximum>)));
        }
        if let Some(inner) = argument(ty, "::std::collections::BTreeMap") {
            let schema = self.resolve(schema).clone();
            unhandled(&schema, &[], at)?;
            let values = schema
                .get("additionalProperties")
                .cloned()
                .unwrap_or(Value::Bool(true));
            return Ok(self
                .mirror(inner, &values, &format!("{at}/additionalProperties"), owner)?
                .map(|value| quote!(::std::collections::BTreeMap<::std::string::String, #value>)));
        }
        let schema = self.resolve(schema).clone();
        match text.as_str() {
            "::std::string::String" => self.text(&schema, at, owner),
            "::uuid::Uuid" => {
                unhandled(
                    &schema,
                    &["pattern", "format", "minLength", "maxLength"],
                    at,
                )?;
                let (lowercase, v4) = match schema.get("pattern").and_then(Value::as_str) {
                    Some(UUID_V4) => (true, true),
                    Some(UUID) => (true, false),
                    None => (false, false),
                    Some(other) => {
                        return Err(format!("{at}: UUID pattern {other} has no bound type"));
                    }
                };
                for key in ["minLength", "maxLength"] {
                    if schema.get(key).is_some_and(|length| length != 36) {
                        return Err(format!("{at}: a UUID is 36 characters"));
                    }
                }
                Ok(Some(quote!(wire::WireUuid<#lowercase, #v4>)))
            }
            "::std::net::IpAddr" => {
                unhandled(&schema, &["format"], at)?;
                Ok(Some(quote!(wire::CanonicalIp)))
            }
            "u8" | "u16" | "u32" | "u64" | "i64" | "Integer" | "crate::integer::Integer" => {
                unhandled(
                    &schema,
                    &["minimum", "maximum", "exclusiveMinimum", "const", "format"],
                    at,
                )?;
                if let Some(format) = schema.get("format").and_then(Value::as_str)
                    && !["int64", "uint8"].contains(&format)
                {
                    return Err(format!("{at}: integer format {format} has no bound type"));
                }
                let (mut minimum, mut maximum) = (i128::MIN, i128::MAX);
                if let Some(value) = schema.get("minimum") {
                    minimum = integer_bound(value, at)?;
                }
                if let Some(value) = schema.get("exclusiveMinimum") {
                    minimum = minimum.max(integer_bound(value, at)? + 1);
                }
                if let Some(value) = schema.get("maximum") {
                    maximum = integer_bound(value, at)?;
                }
                if let Some(value) = schema.get("const") {
                    minimum = integer_bound(value, at)?;
                    maximum = minimum;
                }
                // Every integer goes through `Int`, which reads only integer
                // tokens (`-0` is zero) whatever its bounds.
                let (minimum, maximum) = (literal(minimum), literal(maximum));
                Ok(Some(quote!(wire::Int<#ty, #minimum, #maximum>)))
            }
            "f64" => {
                unhandled(&schema, &["minimum", "maximum", "exclusiveMinimum"], at)?;
                let exclusive = schema.get("exclusiveMinimum").is_some();
                let minimum = match schema.get("minimum").or(schema.get("exclusiveMinimum")) {
                    Some(value) => integer_bound(value, at)?,
                    None => i128::MIN,
                };
                let maximum = match schema.get("maximum") {
                    Some(value) => integer_bound(value, at)?,
                    None => i128::MAX,
                };
                if schema.get("minimum").is_some() && exclusive {
                    return Err(format!("{at}: both minimum and exclusiveMinimum"));
                }
                let (minimum, maximum) = (literal(minimum), literal(maximum));
                Ok(Some(quote!(wire::Float<#minimum, #maximum, #exclusive>)))
            }
            "bool" => {
                unhandled(&schema, &["const"], at)?;
                Ok(schema
                    .get("const")
                    .and_then(Value::as_bool)
                    .map(|value| quote!(wire::Flag<#value>)))
            }
            _ if has_constraint(&schema) => Err(format!(
                "{at}: field type {text} has no bound type for its constraints"
            )),
            _ => Ok(None),
        }
    }

    /// The text rules and default functions the attributes name.
    pub(super) fn items(self) -> Vec<Item> {
        let mut items: Vec<Item> = vec![parse_quote!(
            use crate::wire_check as wire;
        )];
        for (name, checks) in self.rules.into_values() {
            items.push(parse_quote!(pub(crate) struct #name;));
            items.push(parse_quote! {
                impl wire::TextRule for #name {
                    fn holds(value: &str) -> bool {
                        #checks
                    }
                }
            });
        }
        items.extend(self.defaults);
        let names = self.default_names;
        items.push(parse_quote! {
            /// Every contract default, decoded once (`wire_check` tests).
            #[cfg(test)]
            pub(crate) fn decode_every_default() {
                #(let _ = #names();)*
            }
        });
        items
    }
}
